//! `credentials.v1`: the non-secret fence a node keeps across a restart.

use std::collections::BTreeMap;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Instant;

use gateway_distribution::cache::{CREDENTIALS_FILE, Cache};
use gateway_distribution::clock::{Clock, TestClock};
use gateway_policy::api_key;
use gateway_policy::credential_set::{
    ConsumerRecord, CredentialRecord, Denied, FullSet, Nack, SetData, VerifierKey,
};
use gateway_policy::registry::{CredentialRegistry, Fence, KeyFailure};

fn dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("zaaf-cred-{label}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
    dir
}

fn cache(dir: &Path) -> (Cache, Arc<std::sync::Mutex<Vec<String>>>) {
    let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
    let sink = Arc::clone(&seen);
    let cache = Cache::open(
        dir,
        "edge-1",
        "0.2.0",
        vec!["credential_sets".into()],
        TestClock::new(1_000) as Arc<dyn Clock>,
        Arc::new(move |_, name, fields| {
            sink.lock().unwrap().push(format!("{name} {fields}"));
        }),
    )
    .unwrap();
    (cache, seen)
}

fn fence() -> Fence {
    let mut f = Fence {
        epoch: 2,
        generation: 41,
        tombstones: BTreeMap::new(),
        denied: BTreeMap::new(),
    };
    f.tombstones.insert([9; 10], 1_900_000_000);
    f.tombstones.insert([3; 10], 1_900_000_500);
    f
}

#[test]
fn the_fence_round_trips_and_holds_nothing_secret() {
    let dir = dir("roundtrip");
    let (cache, _) = cache(&dir);
    let mut all = BTreeMap::new();
    all.insert("partners".to_string(), fence());
    cache.store_credentials(&all).unwrap();
    assert_eq!(cache.load_credentials(), all);
    let text = std::fs::read_to_string(dir.join(CREDENTIALS_FILE)).unwrap();
    for forbidden in ["mac", "verifier", "scopes", "consumer", "secret"] {
        assert!(!text.contains(forbidden), "{forbidden} in {text}");
    }
    let mode = std::fs::metadata(dir.join(CREDENTIALS_FILE))
        .unwrap()
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_missing_file_gives_nothing_and_a_corrupt_one_is_set_aside() {
    let dir = dir("corrupt");
    let (cache, seen) = cache(&dir);
    assert!(cache.load_credentials().is_empty());
    let mut all = BTreeMap::new();
    all.insert("partners".to_string(), fence());
    cache.store_credentials(&all).unwrap();
    let path = dir.join(CREDENTIALS_FILE);
    let mut bytes = std::fs::read(&path).unwrap();
    let last = bytes.len() - 3;
    bytes[last] ^= 1;
    std::fs::write(&path, bytes).unwrap();
    assert!(cache.load_credentials().is_empty());
    assert!(dir.join("credentials.v1.rejected").exists());
    assert!(seen.lock().unwrap().iter().any(|line| {
        line.starts_with("cache_rejected")
            && line.contains(CREDENTIALS_FILE)
            && line.contains("checksum")
    }));
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_file_of_another_node_is_not_used() {
    let dir = dir("other-node");
    let (cache, _) = cache(&dir);
    let mut all = BTreeMap::new();
    all.insert("partners".to_string(), fence());
    cache.store_credentials(&all).unwrap();
    let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
    let sink = Arc::clone(&seen);
    let other = Cache::open(
        &dir,
        "edge-2",
        "0.2.0",
        vec![],
        TestClock::new(1_000) as Arc<dyn Clock>,
        Arc::new(move |_, name, fields| {
            sink.lock().unwrap().push(format!("{name} {fields}"));
        }),
    )
    .unwrap();
    assert!(other.load_credentials().is_empty());
    assert!(dir.join("credentials.v1.rejected").exists());
    let lines = seen.lock().unwrap();
    assert!(
        lines
            .iter()
            .any(|line| line.starts_with("cache_rejected") && line.contains("node_mismatch")),
        "{lines:?}"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_stale_temporary_file_is_removed_at_start() {
    let dir = dir("stale");
    std::fs::write(dir.join("credentials.v1.tmp-123"), b"left by a crash").unwrap();
    let (_cache, _) = cache(&dir);
    assert!(!dir.join("credentials.v1.tmp-123").exists());
    std::fs::remove_dir_all(dir).unwrap();
}

/// 32 key sets, each with 10,000 tombstones (the most a key set's live set
/// carries): the file is stored, read back whole and well under the cap.
#[test]
fn the_most_a_node_can_hold_is_stored_and_read_back() {
    let dir = dir("worst");
    let (cache, _) = cache(&dir);
    let mut all = BTreeMap::new();
    for set in 0..32u8 {
        let mut f = Fence {
            epoch: 7,
            generation: 1_000_000 + u64::from(set),
            tombstones: BTreeMap::new(),
            denied: BTreeMap::new(),
        };
        for n in 0..10_000u32 {
            let mut id = [set; 10];
            id[..4].copy_from_slice(&n.to_be_bytes());
            f.tombstones.insert(id, 1_900_000_000 + i64::from(n));
        }
        all.insert(format!("set-{set:02}"), f);
    }
    cache.store_credentials(&all).unwrap();
    let size = std::fs::metadata(dir.join(CREDENTIALS_FILE)).unwrap().len();
    eprintln!("worst-case credentials.v1: {size} bytes");
    assert!(size < gateway_distribution::cache::CREDENTIALS_CAP);
    assert_eq!(cache.load_credentials(), all);
    std::fs::remove_dir_all(dir).unwrap();
}

/// A key set that revokes certificates nobody registered keeps their hashes
/// in the file, and reads them back as hashes, not as ids.
#[test]
fn a_denied_certificate_and_key_hash_round_trip() {
    let dir = dir("denied");
    let (cache, _) = cache(&dir);
    let mut with_hashes = fence();
    with_hashes
        .denied
        .insert(Denied::cert([0xab; 32]), 1_900_000_100);
    with_hashes
        .denied
        .insert(Denied::spki([0x01; 32]), 1_900_000_200);
    let mut all = BTreeMap::new();
    all.insert("certs".to_string(), with_hashes);
    all.insert("partners".to_string(), fence());
    cache.store_credentials(&all).unwrap();
    assert_eq!(cache.load_credentials(), all);
    let text = std::fs::read_to_string(dir.join(CREDENTIALS_FILE)).unwrap();
    assert!(
        text.contains(&format!("cert:{}", "ab".repeat(32))),
        "{text}"
    );
    assert!(
        text.contains(&format!("spki:{}", "01".repeat(32))),
        "{text}"
    );
    std::fs::remove_dir_all(dir).unwrap();
}

/// Revocations of certificates nobody registered count toward the same
/// 10,000 a key set may keep, and their text form is the longest record the
/// file holds: 32 sets of 10,000 tombstones and 10,000 hashes each are
/// stored, read back whole and under the cap.
#[test]
fn the_most_a_node_can_hold_with_certificate_hashes_is_stored_and_read_back() {
    let dir = dir("worst-hashes");
    let (cache, _) = cache(&dir);
    let mut all = BTreeMap::new();
    for set in 0..32u8 {
        let mut f = Fence {
            epoch: 7,
            generation: 1_000_000 + u64::from(set),
            tombstones: BTreeMap::new(),
            denied: BTreeMap::new(),
        };
        for n in 0..10_000u32 {
            let mut id = [set; 10];
            id[..4].copy_from_slice(&n.to_be_bytes());
            f.tombstones.insert(id, 1_900_000_000 + i64::from(n));
            let mut hash = [set; 32];
            hash[..4].copy_from_slice(&n.to_be_bytes());
            let denied = if n % 2 == 0 {
                Denied::cert(hash)
            } else {
                Denied::spki(hash)
            };
            f.denied.insert(denied, 1_900_000_000 + i64::from(n));
        }
        all.insert(format!("set-{set:02}"), f);
    }
    cache.store_credentials(&all).unwrap();
    let size = std::fs::metadata(dir.join(CREDENTIALS_FILE)).unwrap().len();
    eprintln!("worst-case credentials.v1 with hashes: {size} bytes");
    assert!(size < gateway_distribution::cache::CREDENTIALS_CAP);
    assert_eq!(cache.load_credentials(), all);
    std::fs::remove_dir_all(dir).unwrap();
}

/// What the file is for: through the registry's persist callback, then a
/// fresh registry restored from the file refuses an older set and a
/// revoked id listed as active again.
#[test]
fn a_restart_from_the_file_refuses_an_older_set_and_a_resurrected_id() {
    let dir = dir("restart");
    let (cache, _) = cache(&dir);
    let now = Instant::now();

    let live = || {
        let mut data = SetData::default();
        data.consumers.insert(
            Arc::from("acme"),
            ConsumerRecord::new("acme", "default", vec!["orders:read".into()], Vec::new()),
        );
        data.keys
            .insert(1, VerifierKey::new(1, vec![7u8; 32]).unwrap());
        data.credentials.insert(
            [1; 10],
            CredentialRecord {
                lookup_id: [1; 10],
                vk_version: 1,
                mac: api_key::mac(&[7u8; 32], &[1; 10], &[5u8; 32]),
                consumer: Arc::from("acme"),
                expires_at: 2_000,
            },
        );
        data.tombstones.insert([9; 10], 3_000);
        data
    };
    let full = |generation: u64, data: SetData| FullSet {
        epoch: 1,
        generation,
        issued_at: 100,
        content_sha256: data.digest(),
        data,
    };

    let registry = CredentialRegistry::new();
    let handle = registry.channel("partners");
    let mut persist = |fence: &Fence| {
        let all = registry.fences_with("partners", fence);
        cache.store_credentials(&all).is_ok()
    };
    handle
        .apply_full(full(3, live()), &mut persist, now)
        .unwrap();

    // A new process: nothing in memory, the fence read from the file.
    let (restarted, _) = self::cache(&dir);
    let loaded = restarted.load_credentials();
    let registry = CredentialRegistry::new();
    let fresh = registry.channel("partners");
    fresh.restore(
        loaded
            .get("partners")
            .cloned()
            .expect("the key set is in the file"),
    );
    assert_eq!(fresh.held_state(), None);
    let mut ok = |_: &Fence| true;
    assert_eq!(
        fresh.apply_full(full(2, live()), &mut ok, now).unwrap_err(),
        Nack::GenerationConflict
    );

    let mut revived = live();
    revived.tombstones.clear();
    revived.credentials.insert(
        [9; 10],
        CredentialRecord {
            lookup_id: [9; 10],
            vk_version: 1,
            mac: api_key::mac(&[7u8; 32], &[9; 10], &[5u8; 32]),
            consumer: Arc::from("acme"),
            expires_at: 2_000,
        },
    );
    let applied = fresh.apply_full(full(4, revived), &mut ok, now).unwrap();
    assert_eq!(applied.resurrected, 1);
    let key = api_key::parse(&api_key::format_key(&[9; 10], &[5u8; 32])).unwrap();
    assert_eq!(fresh.verify(&key, 50).unwrap_err(), KeyFailure::Resurrected);
    std::fs::remove_dir_all(dir).unwrap();
}
