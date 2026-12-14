mod common;

use std::time::{Duration, Instant};

use gateway_policy::{EARLY_REFRESH_INTERVAL, JwksCache, JwksError, KeySet, MAX_JWKS_BYTES};
use serde_json::json;

#[test]
fn keeps_rsa_signing_keys_by_kid() {
    let a = common::rsa_key(2048);
    let set = KeySet::parse(&common::jwks(&[common::jwk(&a, "a")])).unwrap();
    assert_eq!(set.len(), 1);
    assert!(set.get("a").unwrap().public_eq(&a));
    assert!(set.get("b").is_none());
}

#[test]
fn ignores_keys_that_are_not_rs256_signing_keys() {
    let a = common::rsa_key(2048);
    let good = common::jwk(&a, "good");
    let mut enc = common::jwk(&a, "enc");
    enc["use"] = json!("enc");
    let mut es = common::jwk(&a, "es");
    es["alg"] = json!("ES256");
    let mut ops = common::jwk(&a, "ops");
    ops["key_ops"] = json!(["encrypt"]);
    let mut no_kid = common::jwk(&a, "x");
    no_kid.as_object_mut().unwrap().remove("kid");
    let ec = json!({ "kty": "EC", "kid": "ec", "crv": "P-256", "x": "AA", "y": "AA" });
    let mut even_e = common::jwk(&a, "even");
    even_e["e"] = json!(common::b64(&[1, 0, 0]));
    let set = KeySet::parse(&common::jwks(&[good, enc, es, ops, no_kid, ec, even_e])).unwrap();
    assert_eq!(set.len(), 1);
    assert!(set.get("good").is_some());
}

#[test]
fn ignores_keys_with_a_weak_exponent_or_an_even_modulus() {
    let a = common::rsa_key(2048);
    let n = a.rsa().unwrap().n().to_vec();
    let with = |kid: &str, n: &[u8], e: &[u8]| {
        let mut jwk = common::jwk(&a, kid);
        jwk["n"] = json!(common::b64(n));
        jwk["e"] = json!(common::b64(e));
        jwk
    };
    let mut even_n = n.clone();
    *even_n.last_mut().unwrap() &= 0xfe;
    let set = KeySet::parse(&common::jwks(&[
        common::jwk(&a, "good"),
        with("one", &n, &[1]),
        with("three", &n, &[3]),
        with("below", &n, &[1, 0, 0]),
        with("below-odd", &n, &[0, 0xff, 0xff]),
        with("too-big", &n, &[1, 0, 0, 0, 0, 0, 0, 0, 1]),
        with("even-n", &even_n, &[1, 0, 1]),
    ]))
    .unwrap();
    assert_eq!(set.len(), 1);
    assert!(set.get("good").is_some());
    // 65537 itself and a large odd exponent below 2^64 are kept.
    let set = KeySet::parse(&common::jwks(&[
        with("f4", &n, &[1, 0, 1]),
        with("big", &n, &[0xff; 8]),
    ]))
    .unwrap();
    assert_eq!(set.len(), 2);
}

#[test]
fn ignores_keys_that_carry_private_members() {
    let a = common::rsa_key(2048);
    let mut entries = vec![common::jwk(&a, "good")];
    for member in ["d", "p", "q", "dp", "dq", "qi", "oth"] {
        let mut jwk = common::jwk(&a, member);
        jwk[member] = json!("AQAB");
        entries.push(jwk);
    }
    let set = KeySet::parse(&common::jwks(&entries)).unwrap();
    assert_eq!(set.len(), 1);
    assert!(set.get("good").is_some());
}

#[test]
fn identical_duplicate_kid_is_kept() {
    let a = common::rsa_key(2048);
    let set = KeySet::parse(&common::jwks(&[
        common::jwk(&a, "same"),
        common::jwk(&a, "same"),
    ]))
    .unwrap();
    assert_eq!(set.len(), 1);
    assert!(set.get("same").unwrap().public_eq(&a));
}

#[test]
fn rejects_small_rsa_keys() {
    let small = common::rsa_key(1024);
    assert_eq!(
        KeySet::parse(&common::jwks(&[common::jwk(&small, "small")])).unwrap_err(),
        JwksError::NoUsableKeys
    );
}

#[test]
fn duplicate_kid_is_dropped_as_ambiguous() {
    let a = common::rsa_key(2048);
    let b = common::rsa_key(2048);
    let c = common::rsa_key(2048);
    let set = KeySet::parse(&common::jwks(&[
        common::jwk(&a, "dup"),
        common::jwk(&b, "dup"),
        common::jwk(&c, "c"),
    ]))
    .unwrap();
    assert!(set.get("dup").is_none());
    assert!(set.get("c").is_some());
}

#[test]
fn rejects_documents_that_are_not_usable_jwks() {
    assert_eq!(KeySet::parse(b"not json").unwrap_err(), JwksError::NotJwks);
    assert_eq!(
        KeySet::parse(b"{\"keys\":{}}").unwrap_err(),
        JwksError::NotJwks
    );
    assert_eq!(
        KeySet::parse(b"{\"keys\":[]}").unwrap_err(),
        JwksError::NoUsableKeys
    );
    let padded = vec![b' '; MAX_JWKS_BYTES + 1];
    assert_eq!(KeySet::parse(&padded).unwrap_err(), JwksError::TooLarge);
    let many: Vec<_> = (0..65)
        .map(|i| json!({ "kty": "oct", "kid": i.to_string() }))
        .collect();
    assert_eq!(
        KeySet::parse(&common::jwks(&many)).unwrap_err(),
        JwksError::TooLarge
    );
}

fn one_key_set() -> KeySet {
    KeySet::parse(&common::jwks(&[common::jwk(&common::rsa_key(2048), "k")])).unwrap()
}

#[test]
fn cache_fails_closed_until_the_first_fetch() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    assert!(cache.keys(t0).is_none());
    assert!(cache.refresh_due(t0));
}

#[test]
fn age_is_none_before_the_first_fetch_and_follows_the_clock_after() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    assert_eq!(cache.age(t0), None);
    cache.store(one_key_set(), t0);
    assert_eq!(cache.age(t0), Some(Duration::ZERO));
    assert_eq!(
        cache.age(t0 + Duration::from_secs(42)),
        Some(Duration::from_secs(42))
    );
    // A clock reading before the fetch never panics or goes negative.
    assert_eq!(cache.age(t0 - Duration::from_secs(1)), Some(Duration::ZERO));
    // A later fetch resets the age.
    cache.store(one_key_set(), t0 + Duration::from_secs(100));
    assert_eq!(
        cache.age(t0 + Duration::from_secs(130)),
        Some(Duration::from_secs(30))
    );
}

#[test]
fn cache_serves_keys_until_max_stale_then_fails_closed() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(cache.keys(t0 + Duration::from_secs(900)).is_some());
    assert!(cache.keys(t0 + Duration::from_secs(901)).is_none());
}

#[test]
fn refresh_is_due_before_keys_go_stale() {
    // max_stale below refresh: refetch at three quarters of max_stale, so
    // the fetch is in flight before the keys go stale and a healthy issuer
    // never yields 503.
    let cache = JwksCache::new(300, 60);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(!cache.refresh_due(t0 + Duration::from_secs(44)));
    assert!(cache.refresh_due(t0 + Duration::from_secs(45)));
    assert!(cache.keys(t0 + Duration::from_secs(45)).is_some());
}

#[test]
fn refresh_interval_is_at_least_one_second() {
    let cache = JwksCache::new(300, 1);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(!cache.refresh_due(t0 + Duration::from_millis(999)));
    assert!(cache.refresh_due(t0 + Duration::from_secs(1)));
}

#[test]
fn refresh_is_due_after_the_refresh_interval() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(!cache.refresh_due(t0 + Duration::from_secs(299)));
    assert!(cache.refresh_due(t0 + Duration::from_secs(300)));
}

#[test]
fn early_refresh_is_rate_limited() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(cache.request_early_refresh(t0));
    assert!(cache.refresh_due(t0));
    assert!(!cache.request_early_refresh(t0 + Duration::from_secs(1)));
    cache.clear_early_request();
    assert!(!cache.refresh_due(t0 + Duration::from_secs(1)));
    assert!(cache.request_early_refresh(t0 + EARLY_REFRESH_INTERVAL));
}

#[test]
fn a_successful_store_clears_a_pending_early_refresh() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    assert!(cache.request_early_refresh(t0));
    cache.store(one_key_set(), t0);
    assert!(!cache.refresh_due(t0));
}
