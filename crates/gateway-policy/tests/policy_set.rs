mod common;

use std::net::IpAddr;
use std::time::{Duration, Instant, UNIX_EPOCH};

use gateway_config::{
    ClaimMatch, JwtAlgorithm, JwtPolicy, LocalRateLimit, Policy, RateLimitKey, TokenProfile,
};
use gateway_policy::{
    KeySet, Now, PolicySet, Rejection, RequestFacts, StateReset, policy_fingerprint,
};
use openssl::pkey::{PKey, Private};
use serde_json::json;

const NOW: u64 = 1_800_000_000;

fn jwt_policy() -> Policy {
    Policy::Jwt(JwtPolicy {
        id: "jwt".into(),
        algorithm: JwtAlgorithm::RS256,
        issuer: "https://issuer.example.test".into(),
        audience: "orders".into(),
        jwks_url: "https://issuer.example.test/jwks".into(),
        refresh_seconds: 300,
        max_stale_seconds: 900,
        clock_skew_seconds: 30,
        identity: None,
        allow_any_authenticated: None,
        forward_credential: None,
        token_profile: None,
        required_claims: None,
    })
}

fn limit(id: &str, key: RateLimitKey, burst: u64) -> Policy {
    Policy::LocalRateLimit(LocalRateLimit {
        id: id.into(),
        rate_per_second: 1,
        burst,
        key,
    })
}

fn token(key: &PKey<Private>, sub: &str) -> String {
    let header = json!({ "alg": "RS256", "kid": "k1" });
    let claims = json!({
        "iss": "https://issuer.example.test", "aud": "orders", "sub": sub, "exp": NOW + 300
    });
    format!("Bearer {}", common::sign(&header, &claims, key))
}

fn now(t0: Instant) -> Now {
    Now {
        monotonic: t0,
        wall: UNIX_EPOCH + Duration::from_secs(NOW),
    }
}

fn ip() -> Option<IpAddr> {
    Some("10.0.0.7".parse().unwrap())
}

fn eval(set: &PolicySet, ids: &[&str], auth: &[&str], t: Now) -> Result<Option<String>, Rejection> {
    let ids: Vec<String> = ids.iter().map(|s| s.to_string()).collect();
    set.evaluate(
        &ids,
        RequestFacts {
            authorization: auth,
            client_ip: ip(),
            client_cert: None,
        },
        t,
    )
    .map(|identity| identity.map(|i| i.subject))
}

fn set_with_keys(policies: &[Policy], key: &PKey<Private>, t0: Instant) -> PolicySet {
    let set = PolicySet::new(policies);
    for source in set.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(key, "k1")])).unwrap();
        source.cache.store(keys, t0);
    }
    set
}

#[test]
fn missing_token_and_unfetched_keys_fail_closed() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = PolicySet::new(&[jwt_policy()]);
    assert_eq!(
        eval(&set, &["jwt"], &[], now(t0)),
        Err(Rejection::MissingToken)
    );
    let auth = token(&key, "user-1");
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], now(t0)),
        Err(Rejection::KeysUnavailable)
    );
}

#[test]
fn valid_token_yields_the_subject() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(&[jwt_policy()], &key, t0);
    let auth = token(&key, "user-1");
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], now(t0)),
        Ok(Some("user-1".into()))
    );
    assert_eq!(
        eval(&set, &["jwt"], &["Bearer x.y.z"], now(t0)),
        Err(Rejection::InvalidToken)
    );
}

#[test]
fn keys_older_than_max_stale_fail_closed() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(&[jwt_policy()], &key, t0);
    let auth = token(&key, "user-1");
    let late = Now {
        monotonic: t0 + Duration::from_secs(901),
        ..now(t0)
    };
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], late),
        Err(Rejection::KeysUnavailable)
    );
}

#[test]
fn unknown_kid_requests_one_early_refresh() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(&[jwt_policy()], &key, t0);
    let header = json!({ "alg": "RS256", "kid": "rotated" });
    let claims = json!({ "iss": "https://issuer.example.test", "aud": "orders", "sub": "u", "exp": NOW + 300 });
    let auth = format!("Bearer {}", common::sign(&header, &claims, &key));
    let cache = set.jwks_sources()[0].cache.clone();
    assert!(!cache.refresh_due(t0));
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], now(t0)),
        Err(Rejection::InvalidToken)
    );
    assert!(cache.refresh_due(t0));
}

#[test]
fn client_ip_limit_returns_429_with_retry_after() {
    let t0 = Instant::now();
    let set = PolicySet::new(&[limit("ip", RateLimitKey::ClientIp, 2)]);
    assert_eq!(eval(&set, &["ip"], &[], now(t0)), Ok(None));
    assert_eq!(eval(&set, &["ip"], &[], now(t0)), Ok(None));
    assert_eq!(
        eval(&set, &["ip"], &[], now(t0)),
        Err(Rejection::RateLimited {
            retry_after_secs: 1
        })
    );
}

#[test]
fn jwt_runs_before_rate_limits_whatever_the_listed_order() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(
        &[jwt_policy(), limit("ip", RateLimitKey::ClientIp, 1)],
        &key,
        t0,
    );
    // Refused tokens never reach (or spend) the rate limit.
    for _ in 0..3 {
        assert_eq!(
            eval(&set, &["ip", "jwt"], &[], now(t0)),
            Err(Rejection::MissingToken)
        );
    }
    let auth = token(&key, "user-1");
    assert_eq!(
        eval(&set, &["ip", "jwt"], &[auth.as_str()], now(t0)),
        Ok(Some("user-1".into()))
    );
    assert!(matches!(
        eval(&set, &["ip", "jwt"], &[auth.as_str()], now(t0)),
        Err(Rejection::RateLimited { .. })
    ));
}

#[test]
fn subject_limits_are_per_subject() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(
        &[jwt_policy(), limit("sub", RateLimitKey::JwtSubject, 1)],
        &key,
        t0,
    );
    let alice = token(&key, "alice");
    let bob = token(&key, "bob");
    assert!(eval(&set, &["jwt", "sub"], &[alice.as_str()], now(t0)).is_ok());
    assert!(matches!(
        eval(&set, &["jwt", "sub"], &[alice.as_str()], now(t0)),
        Err(Rejection::RateLimited { .. })
    ));
    assert!(eval(&set, &["jwt", "sub"], &[bob.as_str()], now(t0)).is_ok());
}

#[test]
fn subject_limits_are_per_issuer() {
    // One jwt_subject limit shared by routes with different JWT policies:
    // `alice` at issuer B must not spend the bucket of `alice` at issuer A.
    let policy = |id: &str, issuer: &str| {
        Policy::Jwt(JwtPolicy {
            id: id.into(),
            algorithm: JwtAlgorithm::RS256,
            issuer: issuer.into(),
            audience: "orders".into(),
            jwks_url: format!("{issuer}/jwks"),
            refresh_seconds: 300,
            max_stale_seconds: 900,
            clock_skew_seconds: 30,
            identity: None,
            allow_any_authenticated: None,
            forward_credential: None,
            token_profile: None,
            required_claims: None,
        })
    };
    let (key_a, key_b) = (common::rsa_key(2048), common::rsa_key(2048));
    let t0 = Instant::now();
    let set = PolicySet::new(&[
        policy("a", "https://a.example.test"),
        policy("b", "https://b.example.test"),
        limit("sub", RateLimitKey::JwtSubject, 1),
    ]);
    for source in set.jwks_sources() {
        let key = if source.policy_id == "a" {
            &key_a
        } else {
            &key_b
        };
        let keys = KeySet::parse(&common::jwks(&[common::jwk(key, "k1")])).unwrap();
        source.cache.store(keys, t0);
    }
    let token = |key: &PKey<Private>, issuer: &str| {
        let header = json!({ "alg": "RS256", "kid": "k1" });
        let claims = json!({ "iss": issuer, "aud": "orders", "sub": "alice", "exp": NOW + 300 });
        format!("Bearer {}", common::sign(&header, &claims, key))
    };
    let alice_b = token(&key_b, "https://b.example.test");
    let alice_a = token(&key_a, "https://a.example.test");
    assert!(eval(&set, &["b", "sub"], &[alice_b.as_str()], now(t0)).is_ok());
    assert_eq!(
        eval(&set, &["a", "sub"], &[alice_a.as_str()], now(t0)),
        Ok(Some("alice".into()))
    );
    assert!(matches!(
        eval(&set, &["b", "sub"], &[alice_b.as_str()], now(t0)),
        Err(Rejection::RateLimited { .. })
    ));
}

#[test]
fn unknown_policy_id_fails_closed() {
    let set = PolicySet::new(&[]);
    assert_eq!(
        eval(&set, &["ghost"], &[], now(Instant::now())),
        Err(Rejection::InvalidToken)
    );
}

#[test]
fn rejections_map_to_status_code_and_headers() {
    assert_eq!(Rejection::MissingToken.status(), 401);
    assert_eq!(
        Rejection::MissingToken.headers(),
        [("www-authenticate", "Bearer".to_string())]
    );
    assert_eq!(Rejection::InvalidToken.status(), 401);
    assert_eq!(Rejection::InvalidToken.code(), "unauthorized");
    assert_eq!(
        Rejection::InvalidToken.headers(),
        [(
            "www-authenticate",
            "Bearer error=\"invalid_token\"".to_string()
        )]
    );
    assert_eq!(Rejection::KeysUnavailable.headers(), []);
    assert_eq!(Rejection::KeysUnavailable.status(), 503);
    assert_eq!(Rejection::KeysUnavailable.code(), "jwks_unavailable");
    let limited = Rejection::RateLimited {
        retry_after_secs: 3,
    };
    assert_eq!((limited.status(), limited.code()), (429, "rate_limited"));
    assert_eq!(limited.headers(), [("retry-after", "3".to_string())]);
}

#[test]
fn fingerprint_changes_only_with_the_settings() {
    let a = PolicySet::new(&[jwt_policy(), limit("ip", RateLimitKey::ClientIp, 2)]);
    let b = PolicySet::new(&[jwt_policy(), limit("ip", RateLimitKey::ClientIp, 3)]);
    assert_eq!(a.fingerprint("jwt"), b.fingerprint("jwt"));
    assert_ne!(a.fingerprint("ip"), b.fingerprint("ip"));
    assert_eq!(a.fingerprint("ghost"), None);
}

#[test]
fn fingerprint_covers_every_setting() {
    type Change<T> = (&'static str, fn(&mut T));
    let Policy::Jwt(base) = jwt_policy() else {
        unreachable!()
    };
    let fp = |p: &JwtPolicy| policy_fingerprint(&Policy::Jwt(p.clone()));
    let changes: [Change<JwtPolicy>; 10] = [
        ("id", |p| p.id = "other".into()),
        ("issuer", |p| p.issuer.push('/')),
        ("audience", |p| p.audience = "billing".into()),
        ("jwks_url", |p| p.jwks_url.push_str("?v=2")),
        ("refresh_seconds", |p| p.refresh_seconds += 1),
        ("max_stale_seconds", |p| p.max_stale_seconds += 1),
        ("clock_skew_seconds", |p| p.clock_skew_seconds += 1),
        ("identity", |p| p.identity = Some(Default::default())),
        ("allow_any_authenticated", |p| {
            p.allow_any_authenticated = Some(true)
        }),
        ("forward_credential", |p| p.forward_credential = Some(false)),
    ];
    for (name, change) in changes {
        let mut p = base.clone();
        change(&mut p);
        assert_ne!(fp(&base), fp(&p), "{name}");
    }
    let Policy::LocalRateLimit(base) = limit("ip", RateLimitKey::ClientIp, 5) else {
        unreachable!()
    };
    let fl = |l: &LocalRateLimit| policy_fingerprint(&Policy::LocalRateLimit(l.clone()));
    let changes: [Change<LocalRateLimit>; 4] = [
        ("id", |l| l.id = "other".into()),
        ("rate_per_second", |l| l.rate_per_second += 1),
        ("burst", |l| l.burst += 1),
        ("key", |l| l.key = RateLimitKey::JwtSubject),
    ];
    for (name, change) in changes {
        let mut l = base.clone();
        change(&mut l);
        assert_ne!(fl(&base), fl(&l), "{name}");
    }
    // Same settings, separate sets: same fingerprint.
    let a = PolicySet::new(&[jwt_policy()]);
    let b = PolicySet::new(&[jwt_policy()]);
    assert_eq!(a.fingerprint("jwt"), b.fingerprint("jwt"));
}

#[test]
fn unchanged_policies_keep_their_bucket_and_changed_ones_start_fresh() {
    let t0 = Instant::now();
    let first = PolicySet::new(&[limit("ip", RateLimitKey::ClientIp, 2)]);
    assert!(eval(&first, &["ip"], &[], now(t0)).is_ok());
    assert!(eval(&first, &["ip"], &[], now(t0)).is_ok());
    assert!(
        eval(&first, &["ip"], &[], now(t0)).is_err(),
        "burst of 2 used up"
    );

    let (kept, resets) =
        PolicySet::carry_over(&[limit("ip", RateLimitKey::ClientIp, 2)], Some(&first));
    assert!(resets.is_empty());
    assert!(
        eval(&kept, &["ip"], &[], now(t0)).is_err(),
        "same bucket carried over"
    );

    let (fresh, resets) =
        PolicySet::carry_over(&[limit("ip", RateLimitKey::ClientIp, 3)], Some(&kept));
    assert_eq!(
        resets,
        [StateReset {
            kind: "rate_limit",
            policy_id: "ip".into()
        }]
    );
    assert!(
        eval(&fresh, &["ip"], &[], now(t0)).is_ok(),
        "changed policy starts full"
    );
}

#[test]
fn unchanged_jwt_policies_share_their_jwks_cache_and_changed_ones_reset_it() {
    let first = PolicySet::new(&[jwt_policy()]);
    let (kept, resets) = PolicySet::carry_over(&[jwt_policy()], Some(&first));
    assert!(resets.is_empty());
    assert!(std::sync::Arc::ptr_eq(
        &first.jwks_sources()[0].cache,
        &kept.jwks_sources()[0].cache
    ));

    let Policy::Jwt(mut moved) = jwt_policy() else {
        unreachable!()
    };
    moved.audience = "billing".into();
    let (fresh, resets) = PolicySet::carry_over(&[Policy::Jwt(moved)], Some(&kept));
    assert_eq!(
        resets,
        [StateReset {
            kind: "jwks",
            policy_id: "jwt".into()
        }]
    );
    assert!(!std::sync::Arc::ptr_eq(
        &kept.jwks_sources()[0].cache,
        &fresh.jwks_sources()[0].cache
    ));
}

#[test]
fn a_reload_that_changes_only_the_required_claims_enforces_the_new_rule_and_keeps_the_keys() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let first = set_with_keys(&[jwt_policy()], &key, t0);
    let header = json!({ "alg": "RS256", "kid": "k1" });
    let bearer = |token_use: Option<&str>| {
        let mut claims = json!({
            "iss": "https://issuer.example.test", "aud": "orders", "sub": "user-1", "exp": NOW + 300
        });
        if let Some(value) = token_use {
            claims["token_use"] = json!(value);
        }
        format!("Bearer {}", common::sign(&header, &claims, &key))
    };
    let (id_token, access_token) = (bearer(Some("id")), bearer(Some("access")));
    assert!(eval(&first, &["jwt"], &[id_token.as_str()], now(t0)).is_ok());

    let Policy::Jwt(mut strict) = jwt_policy() else {
        unreachable!()
    };
    strict.required_claims = Some(vec![ClaimMatch {
        name: "token_use".into(),
        one_of: vec!["access".into()],
    }]);
    let (second, resets) = PolicySet::carry_over(&[Policy::Jwt(strict.clone())], Some(&first));
    assert!(resets.is_empty(), "{resets:?}");
    assert!(std::sync::Arc::ptr_eq(
        &first.jwks_sources()[0].cache,
        &second.jwks_sources()[0].cache
    ));
    assert_ne!(second.fingerprint("jwt"), first.fingerprint("jwt"));
    assert_eq!(
        eval(&second, &["jwt"], &[id_token.as_str()], now(t0)),
        Err(Rejection::InvalidToken)
    );
    assert_eq!(
        eval(&second, &["jwt"], &[bearer(None).as_str()], now(t0)),
        Err(Rejection::InvalidToken)
    );
    assert_eq!(
        eval(&second, &["jwt"], &[access_token.as_str()], now(t0)),
        Ok(Some("user-1".into()))
    );

    // Changing only the profile is a rule change as well: the keys stay.
    strict.token_profile = Some(TokenProfile::Rfc9068);
    let (third, resets) = PolicySet::carry_over(&[Policy::Jwt(strict)], Some(&second));
    assert!(resets.is_empty(), "{resets:?}");
    assert!(std::sync::Arc::ptr_eq(
        &second.jwks_sources()[0].cache,
        &third.jwks_sources()[0].cache
    ));
    assert_eq!(
        eval(&third, &["jwt"], &[access_token.as_str()], now(t0)),
        Err(Rejection::InvalidToken),
        "no type, client_id or jti"
    );

    // Dropping the extra rules returns to the rule of the first set.
    let (fourth, resets) = PolicySet::carry_over(&[jwt_policy()], Some(&third));
    assert!(resets.is_empty(), "{resets:?}");
    assert!(eval(&fourth, &["jwt"], &[id_token.as_str()], now(t0)).is_ok());
}

#[test]
fn new_and_removed_policies_report_no_reset() {
    let first = PolicySet::new(&[limit("old", RateLimitKey::ClientIp, 1)]);
    let (next, resets) =
        PolicySet::carry_over(&[limit("new", RateLimitKey::ClientIp, 1)], Some(&first));
    assert!(resets.is_empty());
    assert_eq!(next.fingerprint("old"), None);
    assert!(next.fingerprint("new").is_some());
}

fn ip_access(id: &str, deny: &str) -> Policy {
    Policy::IpAccess(gateway_config::IpAccessPolicy {
        id: id.into(),
        allow: vec![],
        deny: vec![deny.into()],
    })
}

fn cors(id: &str, origin: &str) -> Policy {
    Policy::Cors(gateway_config::CorsPolicy {
        id: id.into(),
        allow_origins: vec![origin.into()],
        allow_methods: vec![gateway_config::Method::GET],
        allow_headers: vec![],
        expose_headers: vec![],
        allow_credentials: false,
        max_age_seconds: None,
    })
}

#[test]
fn ip_access_and_cors_are_known_but_skipped_by_evaluate() {
    let t0 = Instant::now();
    let set = PolicySet::new(&[
        ip_access("ip", "10.0.0.0/8"),
        cors("web", "https://a.example"),
    ]);
    // Bound ids are known, so they do not fail closed, and nothing is decided
    // here: the runtime's own steps evaluate both kinds.
    assert_eq!(eval(&set, &["ip", "web"], &[], now(t0)), Ok(None));
    assert!(set.fingerprint("ip").is_some() && set.fingerprint("web").is_some());
    assert!(set.jwks_sources().is_empty());
}

#[test]
fn stateless_policies_never_report_a_state_reset() {
    let old = PolicySet::new(&[
        ip_access("ip", "10.0.0.0/8"),
        cors("web", "https://a.example"),
    ]);
    let (new, resets) = PolicySet::carry_over(
        &[
            ip_access("ip", "192.0.2.0/24"),
            cors("web", "https://b.example"),
        ],
        Some(&old),
    );
    assert!(resets.is_empty(), "{resets:?}");
    assert_ne!(new.fingerprint("ip"), old.fingerprint("ip"));
}
