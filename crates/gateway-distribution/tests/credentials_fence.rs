//! `credentials.v1`: the non-secret fence a node keeps across a restart.

use std::collections::BTreeMap;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use gateway_distribution::cache::{CREDENTIALS_FILE, Cache};
use gateway_distribution::clock::{Clock, TestClock};
use gateway_policy::registry::Fence;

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
    assert!(
        seen.lock()
            .unwrap()
            .iter()
            .any(|line| line.starts_with("cache_rejected") && line.contains(CREDENTIALS_FILE))
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn a_file_of_another_node_is_not_used() {
    let dir = dir("other-node");
    let (cache, _) = cache(&dir);
    let mut all = BTreeMap::new();
    all.insert("partners".to_string(), fence());
    cache.store_credentials(&all).unwrap();
    let other = Cache::open(
        &dir,
        "edge-2",
        "0.2.0",
        vec![],
        TestClock::new(1_000) as Arc<dyn Clock>,
        Arc::new(|_, _, _| {}),
    )
    .unwrap();
    assert!(other.load_credentials().is_empty());
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn more_tombstones_than_the_limit_are_refused_and_stale_temporary_files_removed() {
    let dir = dir("limit");
    std::fs::write(dir.join("credentials.v1.tmp-123"), b"left by a crash").unwrap();
    let (cache, _) = cache(&dir);
    assert!(!dir.join("credentials.v1.tmp-123").exists());
    let mut big = Fence::default();
    for i in 0..=gateway_distribution::cache::CREDENTIALS_MAX_TOMBSTONES as u64 {
        let mut id = [0u8; 10];
        id[..8].copy_from_slice(&i.to_be_bytes());
        big.tombstones.insert(id, 1_900_000_000);
    }
    let mut all = BTreeMap::new();
    all.insert("partners".to_string(), big);
    assert!(cache.store_credentials(&all).is_err());
    assert!(!dir.join(CREDENTIALS_FILE).exists());
    std::fs::remove_dir_all(dir).unwrap();
}
