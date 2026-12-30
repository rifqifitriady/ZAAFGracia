//! The identity a validated token yields, end to end through a `PolicySet`:
//! signature check first, claims read only afterwards.

mod common;

use std::time::{Duration, Instant, UNIX_EPOCH};

use gateway_config::{JwtAlgorithm, JwtIdentity, JwtPolicy, Policy};
use gateway_policy::{
    AuthMethod, Identity, KeySet, Now, PolicySet, Rejection, RequestFacts, Verified,
};
use openssl::pkey::{PKey, Private};
use serde_json::{Value, json};

const NOW: u64 = 1_800_000_000;

fn jwt(identity: Option<Value>) -> Policy {
    jwt_with(identity, None)
}

fn jwt_with(identity: Option<Value>, forward_credential: Option<bool>) -> Policy {
    Policy::Jwt(JwtPolicy {
        id: "jwt".into(),
        algorithm: JwtAlgorithm::RS256,
        issuer: "https://issuer.example.test".into(),
        audience: "orders".into(),
        jwks_url: "https://issuer.example.test/jwks".into(),
        refresh_seconds: 300,
        max_stale_seconds: 900,
        clock_skew_seconds: 30,
        identity: identity.map(|v| serde_json::from_value::<JwtIdentity>(v).expect("identity")),
        allow_any_authenticated: None,
        forward_credential,
        token_profile: None,
        required_claims: None,
    })
}

fn bearer(key: &PKey<Private>, extra: Value) -> String {
    let mut claims = json!({
        "iss": "https://issuer.example.test", "aud": "orders", "sub": "alice", "exp": NOW + 300
    });
    for (k, v) in extra.as_object().expect("object") {
        claims[k] = v.clone();
    }
    let header = json!({ "alg": "RS256", "kid": "k1" });
    format!("Bearer {}", common::sign(&header, &claims, key))
}

fn evaluate(
    identity: Option<Value>,
    key: &PKey<Private>,
    auth: &str,
) -> Result<Option<Identity>, Rejection> {
    evaluate_with(identity, None, key, auth)
}

fn evaluate_with(
    identity: Option<Value>,
    forward_credential: Option<bool>,
    key: &PKey<Private>,
    auth: &str,
) -> Result<Option<Identity>, Rejection> {
    let t0 = Instant::now();
    let set = PolicySet::new(&[jwt_with(identity, forward_credential)]);
    for source in set.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(key, "k1")])).unwrap();
        source.cache.store(keys, t0);
    }
    let now = Now {
        monotonic: t0,
        wall: UNIX_EPOCH + Duration::from_secs(NOW),
    };
    set.evaluate(
        &["jwt".to_string()],
        RequestFacts {
            authorization: &[auth],
            client_ip: None,
            client_cert: None,
        },
        now,
    )
}

#[test]
fn a_policy_with_an_identity_block_yields_scopes_roles_tenant_and_claims() {
    let key = common::rsa_key(2048);
    let auth = bearer(
        &key,
        json!({"scope": "orders:write orders:read", "roles": ["ops"], "tid": "acme", "dept": "billing"}),
    );
    let identity = evaluate(
        Some(json!({
            "role_claim": ["roles"], "tenant_claim": "tid", "claims": ["dept"]
        })),
        &key,
        &auth,
    )
    .expect("accepted")
    .expect("an identity");
    assert_eq!(identity.method, AuthMethod::Jwt);
    assert_eq!(identity.policy_id, "jwt");
    assert_eq!(identity.subject, "alice");
    assert_eq!(identity.consumer.as_deref(), Some("jwt:alice"));
    assert_eq!(&*identity.scopes, ["orders:read", "orders:write"]);
    assert_eq!(&*identity.roles, ["ops"]);
    assert_eq!(&*identity.tenant, "acme");
    assert_eq!(
        &*identity.claims,
        [("dept".to_string(), "billing".to_string())]
    );
}

#[test]
fn the_identity_says_whether_the_policy_lets_the_credential_through() {
    let key = common::rsa_key(2048);
    let auth = bearer(&key, json!({}));
    // Absent and true are today's behaviour; false is the opt-out. The answer does not depend on
    // whether the policy has an identity block.
    for (identity, forward_credential, expected) in [
        (None, None, true),
        (None, Some(true), true),
        (None, Some(false), false),
        (Some(json!({})), None, true),
        (Some(json!({})), Some(false), false),
    ] {
        let found = evaluate_with(identity.clone(), forward_credential, &key, &auth)
            .unwrap()
            .unwrap();
        assert_eq!(
            found.forward_credential, expected,
            "{identity:?} {forward_credential:?}"
        );
    }
}

#[test]
fn a_lower_case_uuid_subject_gets_a_consumer_and_an_upper_case_one_does_not() {
    let key = common::rsa_key(2048);
    let uuid = "123e4567-e89b-12d3-a456-426614174000";
    let found = evaluate(None, &key, &bearer(&key, json!({ "sub": uuid })))
        .unwrap()
        .unwrap();
    assert_eq!(
        found.consumer.as_deref(),
        Some(format!("jwt:{uuid}").as_str())
    );
    let upper = uuid.to_uppercase();
    let found = evaluate(None, &key, &bearer(&key, json!({ "sub": upper })))
        .unwrap()
        .unwrap();
    assert_eq!(found.consumer, None);
    assert_eq!(found.rate_limit_principal(), format!("jwt:{upper}"));
}

#[test]
fn a_policy_without_an_identity_block_reads_no_claim_beyond_the_subject() {
    let key = common::rsa_key(2048);
    let auth = bearer(
        &key,
        json!({"scope": "orders:write", "roles": ["ops"], "tid": "acme"}),
    );
    let identity = evaluate(None, &key, &auth).unwrap().unwrap();
    assert!(identity.scopes.is_empty() && identity.roles.is_empty());
    assert_eq!(&*identity.tenant, "default");
    assert_eq!(identity.subject, "alice");
}

#[test]
fn a_claim_of_the_wrong_shape_is_an_invalid_token_not_a_partial_identity() {
    let key = common::rsa_key(2048);
    for bad in [
        json!({"scope": 5}),
        json!({"scope": ["a", {"b": 1}]}),
        json!({"tid": "Acme Corp"}),
    ] {
        let auth = bearer(&key, bad.clone());
        let result = evaluate(Some(json!({"tenant_claim": "tid"})), &key, &auth);
        // Not `InvalidToken`: the token is genuine, its claims are not readable.
        assert_eq!(result, Err(Rejection::InvalidIdentity), "{bad}");
        // The client sees what it sees for any bad token.
        assert_eq!(
            Rejection::InvalidIdentity.status(),
            Rejection::InvalidToken.status()
        );
        assert_eq!(
            Rejection::InvalidIdentity.code(),
            Rejection::InvalidToken.code()
        );
        assert_eq!(
            Rejection::InvalidIdentity.headers(),
            Rejection::InvalidToken.headers()
        );
    }
}

#[test]
fn claims_of_a_token_with_a_bad_signature_are_never_read() {
    let key = common::rsa_key(2048);
    let other = common::rsa_key(2048);
    // Signed by a key the policy does not trust: the scopes it claims must not matter.
    let auth = bearer(&other, json!({"scope": "admin"}));
    assert_eq!(
        evaluate(Some(json!({})), &key, &auth),
        Err(Rejection::InvalidToken)
    );
    // The claims cannot even be read: a bad signature is still a bad token, not a bad identity. An
    // implementation that read the identity before the signature check would answer `InvalidIdentity`.
    let auth = bearer(&other, json!({"scope": 5, "tid": "BAD"}));
    assert_eq!(
        evaluate(Some(json!({"tenant_claim": "tid"})), &key, &auth),
        Err(Rejection::InvalidToken)
    );
}

#[test]
fn claims_are_read_only_after_every_other_check_of_the_token_passed() {
    let key = common::rsa_key(2048);
    let identity = Some(json!({"tenant_claim": "tid"}));
    // Genuinely signed, unreadable claims, and one other defect each: the other defect wins.
    for (defect, name) in [
        (json!({"exp": NOW - 1_000}), "expired"),
        (json!({"aud": "billing"}), "wrong audience"),
        (json!({"iss": "https://other.example.test"}), "wrong issuer"),
        (json!({"nbf": NOW + 1_000}), "not yet valid"),
    ] {
        let mut extra = json!({"scope": 5, "tid": "BAD"});
        for (k, v) in defect.as_object().unwrap() {
            extra[k] = v.clone();
        }
        let auth = bearer(&key, extra);
        assert_eq!(
            evaluate(identity.clone(), &key, &auth),
            Err(Rejection::InvalidToken),
            "{name}"
        );
    }
    // Without the defect the same claims are an identity failure.
    let auth = bearer(&key, json!({"scope": 5, "tid": "BAD"}));
    assert_eq!(
        evaluate(identity, &key, &auth),
        Err(Rejection::InvalidIdentity)
    );
}

#[test]
fn a_malformed_claim_does_not_matter_to_a_policy_without_an_identity_block() {
    let key = common::rsa_key(2048);
    let auth = bearer(&key, json!({"scope": 5, "tid": {"x": 1}}));
    let identity = evaluate(None, &key, &auth).unwrap().unwrap();
    assert_eq!(identity.subject, "alice");
    assert!(identity.scopes.is_empty());
}

#[test]
fn the_printed_form_of_a_verified_token_carries_no_claim() {
    let verified = Verified {
        subject: "alice-secret-subject".into(),
        claims: json!({"scope": "secret-scope", "dept": "secret-dept"})
            .as_object()
            .cloned()
            .unwrap(),
    };
    let printed = format!("{verified:?}");
    for needle in ["secret-scope", "secret-dept", "alice-secret-subject"] {
        assert!(!printed.contains(needle), "{printed}");
    }
}

#[test]
fn a_change_of_the_identity_fields_alone_keeps_the_keys_and_applies_the_new_rules() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let now = Now {
        monotonic: t0,
        wall: UNIX_EPOCH + Duration::from_secs(NOW),
    };
    let first = PolicySet::new(&[jwt(None)]);
    for source in first.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(&key, "k1")])).unwrap();
        source.cache.store(keys, t0);
    }
    let auth = bearer(&key, json!({"scope": "orders:read"}));
    let ask = |set: &PolicySet| {
        set.evaluate(
            &["jwt".to_string()],
            RequestFacts {
                authorization: &[auth.as_str()],
                client_ip: None,
                client_cert: None,
            },
            now,
        )
    };
    assert!(ask(&first).unwrap().unwrap().scopes.is_empty());

    // An identity block, `allow_any_authenticated` and `forward_credential` are not about the keys.
    let Policy::Jwt(base) = jwt(None) else {
        unreachable!()
    };
    let mut changed = base.clone();
    changed.identity = Some(JwtIdentity::default());
    changed.allow_any_authenticated = Some(true);
    changed.forward_credential = Some(false);
    let (second, resets) = PolicySet::carry_over(&[Policy::Jwt(changed)], Some(&first));
    assert!(resets.is_empty(), "{resets:?}");
    assert!(std::sync::Arc::ptr_eq(
        &first.jwks_sources()[0].cache,
        &second.jwks_sources()[0].cache
    ));
    assert_ne!(first.fingerprint("jwt"), second.fingerprint("jwt"));
    // The cache still holds the keys, and the new rules read the scope.
    let identity = ask(&second).expect("keys survived").expect("identity");
    assert_eq!(&*identity.scopes, ["orders:read"]);
    // `forward_credential: false` of the new policy reaches the identity too.
    assert!(!identity.forward_credential);

    // A change of what decides the keys still resets them.
    let mut moved = base;
    moved.audience = "billing".into();
    let (_, resets) = PolicySet::carry_over(&[Policy::Jwt(moved)], Some(&second));
    assert_eq!(resets.len(), 1);
}

#[test]
fn forward_credential_alone_keeps_the_keys_and_reaches_the_identity() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let now = Now {
        monotonic: t0,
        wall: UNIX_EPOCH + Duration::from_secs(NOW),
    };
    let first = PolicySet::new(&[jwt(None)]);
    for source in first.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(&key, "k1")])).unwrap();
        source.cache.store(keys, t0);
    }
    let auth = bearer(&key, json!({}));
    let ask = |set: &PolicySet| {
        set.evaluate(
            &["jwt".to_string()],
            RequestFacts {
                authorization: &[auth.as_str()],
                client_ip: None,
                client_cert: None,
            },
            now,
        )
    };
    assert!(ask(&first).unwrap().unwrap().forward_credential);
    let (second, resets) = PolicySet::carry_over(&[jwt_with(None, Some(false))], Some(&first));
    assert!(resets.is_empty(), "{resets:?}");
    assert!(std::sync::Arc::ptr_eq(
        &first.jwks_sources()[0].cache,
        &second.jwks_sources()[0].cache
    ));
    assert!(!ask(&second).unwrap().unwrap().forward_credential);
    // And back: the explicit default is the same as no setting.
    let (third, resets) = PolicySet::carry_over(&[jwt_with(None, Some(true))], Some(&second));
    assert!(resets.is_empty(), "{resets:?}");
    assert!(ask(&third).unwrap().unwrap().forward_credential);
}

#[test]
fn each_setting_that_decides_the_keys_resets_them_exactly_once() {
    let first = PolicySet::new(&[jwt(None)]);
    let Policy::Jwt(base) = jwt(None) else {
        unreachable!()
    };
    type Edit = fn(&mut JwtPolicy);
    let edits: [(&str, Edit); 5] = [
        ("issuer", |p| p.issuer = "https://other.example.test".into()),
        ("jwks_url", |p| {
            p.jwks_url = "https://issuer.example.test/other".into();
        }),
        ("refresh_seconds", |p| p.refresh_seconds = 301),
        ("max_stale_seconds", |p| p.max_stale_seconds = 901),
        ("clock_skew_seconds", |p| p.clock_skew_seconds = 31),
    ];
    for (name, edit) in edits {
        let mut changed = base.clone();
        edit(&mut changed);
        let (second, resets) = PolicySet::carry_over(&[Policy::Jwt(changed)], Some(&first));
        assert_eq!(resets.len(), 1, "{name}: {resets:?}");
        assert!(
            !std::sync::Arc::ptr_eq(
                &first.jwks_sources()[0].cache,
                &second.jwks_sources()[0].cache
            ),
            "{name}"
        );
    }
}

mod authorization {
    use super::*;
    use gateway_config::{AuthorizationPolicy, LocalRateLimit, RateLimitKey};
    use gateway_policy::Evaluation;

    fn authorization(rule: Value) -> Policy {
        let mut doc = rule;
        doc["id"] = json!("authz");
        Policy::Authorization(serde_json::from_value::<AuthorizationPolicy>(doc).expect("policy"))
    }

    fn limit() -> Policy {
        Policy::LocalRateLimit(LocalRateLimit {
            id: "limit".into(),
            rate_per_second: 1,
            burst: 1,
            key: RateLimitKey::ClientIp,
        })
    }

    fn decide(set: &PolicySet, ids: &[&str], auth: &str, t0: Instant) -> Evaluation {
        let ids: Vec<String> = ids.iter().map(|s| s.to_string()).collect();
        set.decide(
            &ids,
            RequestFacts {
                authorization: &[auth],
                client_ip: Some("10.0.0.7".parse().unwrap()),
                client_cert: None,
            },
            Now {
                monotonic: t0,
                wall: UNIX_EPOCH + Duration::from_secs(NOW),
            },
        )
    }

    fn set(policies: &[Policy], key: &PKey<Private>, t0: Instant) -> PolicySet {
        let set = PolicySet::new(policies);
        for source in set.jwks_sources() {
            let keys = KeySet::parse(&common::jwks(&[common::jwk(key, "k1")])).unwrap();
            source.cache.store(keys, t0);
        }
        set
    }

    #[test]
    fn a_refusal_by_authorization_is_forbidden_and_keeps_who_was_refused() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let set = set(
            &[
                jwt(Some(json!({}))),
                authorization(json!({"require": {"scopes_any": ["orders:admin"]}})),
            ],
            &key,
            t0,
        );
        let auth = bearer(&key, json!({"scope": "orders:read"}));
        let result = decide(&set, &["jwt", "authz"], &auth, t0);
        assert_eq!(result.rejection, Some(Rejection::Forbidden));
        assert_eq!(result.identity.expect("who").subject, "alice");
        assert_eq!(Rejection::Forbidden.status(), 403);
        assert_eq!(Rejection::Forbidden.code(), "forbidden");
        let allowed = bearer(&key, json!({"scope": "orders:admin"}));
        let ok = decide(&set, &["jwt", "authz"], &allowed, t0);
        assert_eq!((ok.rejection, ok.identity.is_some()), (None, true));
    }

    #[test]
    fn authorization_runs_before_rate_limits_whatever_the_listing_order() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let set = set(
            &[
                jwt(Some(json!({}))),
                limit(),
                authorization(json!({"require": {"scopes_any": ["orders:admin"]}})),
            ],
            &key,
            t0,
        );
        let denied = bearer(&key, json!({"scope": "orders:read"}));
        let allowed = bearer(&key, json!({"scope": "orders:admin"}));
        // The limit is listed first and holds one token. Refusals spend none.
        for _ in 0..3 {
            let r = decide(&set, &["jwt", "limit", "authz"], &denied, t0);
            assert_eq!(r.rejection, Some(Rejection::Forbidden));
        }
        let ok = decide(&set, &["jwt", "limit", "authz"], &allowed, t0);
        assert_eq!(ok.rejection, None);
        let limited = decide(&set, &["jwt", "limit", "authz"], &allowed, t0);
        assert!(matches!(
            limited.rejection,
            Some(Rejection::RateLimited { .. })
        ));
        // A request refused by the limit still says who it was.
        assert_eq!(limited.identity.expect("who").subject, "alice");
    }

    #[test]
    fn without_an_identity_an_authorization_policy_refuses() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let set = set(
            &[authorization(json!({"deny": {"roles_any": ["x"]}}))],
            &key,
            t0,
        );
        let result = decide(&set, &["authz"], "", t0);
        assert_eq!(result.rejection, Some(Rejection::Forbidden));
    }

    #[test]
    fn several_authorization_policies_are_an_intersection() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let mut second = authorization(json!({"require": {"scopes_any": ["b"]}}));
        if let Policy::Authorization(a) = &mut second {
            a.id = "authz-b".into();
        }
        let set = set(
            &[
                jwt(Some(json!({}))),
                authorization(json!({"require": {"scopes_any": ["a"]}})),
                second,
            ],
            &key,
            t0,
        );
        let only_a = bearer(&key, json!({"scope": "a"}));
        let both = bearer(&key, json!({"scope": "a b"}));
        let ids = ["jwt", "authz", "authz-b"];
        assert_eq!(
            decide(&set, &ids, &only_a, t0).rejection,
            Some(Rejection::Forbidden)
        );
        assert_eq!(decide(&set, &ids, &both, t0).rejection, None);
    }

    #[test]
    fn a_token_that_fails_validation_is_401_not_403() {
        let key = common::rsa_key(2048);
        let other = common::rsa_key(2048);
        let t0 = Instant::now();
        let set = set(
            &[
                jwt(Some(json!({}))),
                authorization(json!({"deny": {"scopes_any": ["x"]}})),
            ],
            &key,
            t0,
        );
        let forged = bearer(&other, json!({"scope": "orders:admin"}));
        let result = decide(&set, &["jwt", "authz"], &forged, t0);
        assert_eq!(result.rejection, Some(Rejection::InvalidToken));
        assert!(result.identity.is_none());
    }

    fn consumer_limit() -> Policy {
        Policy::LocalRateLimit(LocalRateLimit {
            id: "per-consumer".into(),
            rate_per_second: 1,
            burst: 1,
            key: RateLimitKey::Consumer,
        })
    }

    fn bearer_for(key: &PKey<Private>, sub: &str) -> String {
        let header = json!({ "alg": "RS256", "kid": "k1" });
        let claims = json!({
            "iss": "https://issuer.example.test", "aud": "orders", "sub": sub, "exp": NOW + 300
        });
        format!("Bearer {}", common::sign(&header, &claims, key))
    }

    #[test]
    fn the_consumer_key_gives_each_consumer_its_own_bucket() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let set = set(&[jwt(None), consumer_limit()], &key, t0);
        let ids = ["jwt", "per-consumer"];
        let alice = bearer_for(&key, "alice");
        let bob = bearer_for(&key, "bob");
        assert_eq!(decide(&set, &ids, &alice, t0).rejection, None);
        let again = decide(&set, &ids, &alice, t0);
        assert!(matches!(
            again.rejection,
            Some(Rejection::RateLimited { .. })
        ));
        // Another consumer is not affected by alice's empty bucket.
        assert_eq!(decide(&set, &ids, &bob, t0).rejection, None);
    }

    #[test]
    fn a_subject_that_is_not_a_slug_still_has_a_bucket_of_its_own() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let set = set(&[jwt(None), consumer_limit()], &key, t0);
        let ids = ["jwt", "per-consumer"];
        let odd = bearer_for(&key, "Alice@Example.test");
        let other_odd = bearer_for(&key, "Bob@Example.test");
        assert_eq!(decide(&set, &ids, &odd, t0).rejection, None);
        assert!(matches!(
            decide(&set, &ids, &odd, t0).rejection,
            Some(Rejection::RateLimited { .. })
        ));
        // Neither shares a bucket with the others, nor with a slug subject.
        assert_eq!(decide(&set, &ids, &other_odd, t0).rejection, None);
        assert_eq!(
            decide(&set, &ids, &bearer_for(&key, "alice"), t0).rejection,
            None
        );
    }

    #[test]
    fn a_deny_of_one_authorization_policy_refuses_what_another_allows_in_either_order() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let mut deny = authorization(json!({"deny": {"roles_any": ["suspended"]}}));
        if let Policy::Authorization(a) = &mut deny {
            a.id = "authz-deny".into();
        }
        let set = set(
            &[
                jwt(Some(json!({"role_claim": ["roles"]}))),
                authorization(json!({"require": {"scopes_any": ["orders:read"]}})),
                deny,
            ],
            &key,
            t0,
        );
        let suspended = bearer(
            &key,
            json!({"scope": "orders:read", "roles": ["suspended"]}),
        );
        let fine = bearer(&key, json!({"scope": "orders:read", "roles": ["viewer"]}));
        for ids in [
            ["jwt", "authz", "authz-deny"],
            ["jwt", "authz-deny", "authz"],
        ] {
            assert_eq!(
                decide(&set, &ids, &suspended, t0).rejection,
                Some(Rejection::Forbidden),
                "{ids:?}"
            );
            assert_eq!(decide(&set, &ids, &fine, t0).rejection, None, "{ids:?}");
        }
    }

    #[test]
    fn an_edited_authorization_policy_is_rebuilt_without_a_reset_and_the_new_rule_applies() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let first = set(
            &[
                jwt(Some(json!({}))),
                authorization(json!({"require": {"scopes_any": ["a"]}})),
            ],
            &key,
            t0,
        );
        let auth = bearer(&key, json!({"scope": "b"}));
        assert_eq!(
            decide(&first, &["jwt", "authz"], &auth, t0).rejection,
            Some(Rejection::Forbidden)
        );
        let (second, resets) = PolicySet::carry_over(
            &[
                jwt(Some(json!({}))),
                authorization(json!({"require": {"scopes_any": ["b"]}})),
            ],
            Some(&first),
        );
        assert!(resets.is_empty(), "{resets:?}");
        assert_eq!(
            decide(&second, &["jwt", "authz"], &auth, t0).rejection,
            None
        );
    }

    #[test]
    fn one_subject_under_two_jwt_policies_has_two_buckets_under_the_consumer_key() {
        let key = common::rsa_key(2048);
        let t0 = Instant::now();
        let Policy::Jwt(mut other) = jwt(None) else {
            unreachable!()
        };
        other.id = "jwt-b".into();
        let set = set(&[jwt(None), Policy::Jwt(other), consumer_limit()], &key, t0);
        let alice = bearer_for(&key, "alice");
        assert_eq!(
            decide(&set, &["jwt", "per-consumer"], &alice, t0).rejection,
            None
        );
        assert!(matches!(
            decide(&set, &["jwt", "per-consumer"], &alice, t0).rejection,
            Some(Rejection::RateLimited { .. })
        ));
        // The same subject, authenticated by the other policy, is not limited by that bucket.
        assert_eq!(
            decide(&set, &["jwt-b", "per-consumer"], &alice, t0).rejection,
            None
        );
    }
}
