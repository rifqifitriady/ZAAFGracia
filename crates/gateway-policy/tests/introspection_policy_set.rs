//! How an `introspection` policy sits in a `PolicySet`: what `decide` does
//! without the runtime's answer, what `decide_with_keys_and_bearer` does with one, what a
//! reload keeps, and how `token_profile` and `required_claims` interact with the
//! JWKS cache that a reload carries over.

use std::net::IpAddr;
use std::sync::Arc;
use std::time::{Duration, Instant, UNIX_EPOCH};

use gateway_config::{
    ClaimMatch, IntrospectionPolicy, JwtAlgorithm, JwtPolicy, Policy, TokenProfile,
};
use gateway_policy::{
    AuthMethod, Bearer, IdentityRules, Now, PolicySet, Rejection, RequestFacts, StateReset, Verdict,
};
use serde_json::{Map, json};

const NOW: u64 = 1_800_000_000;

fn introspection(extra: serde_json::Value) -> Policy {
    let mut base = json!({
        "id": "intro", "endpoint": "https://idp.example.test/introspect",
        "issuer": "https://idp.example.test", "audience": "orders",
        "client_auth": {"type": "bearer", "token_ref": "idp-token"}
    });
    for (key, value) in extra.as_object().unwrap() {
        base[key] = value.clone();
    }
    Policy::Introspection(serde_json::from_value::<IntrospectionPolicy>(base).unwrap())
}

fn jwt(profile: Option<TokenProfile>, required: Option<Vec<ClaimMatch>>) -> Policy {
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
        token_profile: profile,
        required_claims: required,
    })
}

fn now() -> Now {
    Now {
        monotonic: Instant::now(),
        wall: UNIX_EPOCH + Duration::from_secs(NOW),
    }
}

fn facts<'a>() -> RequestFacts<'a> {
    RequestFacts {
        authorization: &["Bearer opaque"],
        client_ip: Some("10.0.0.7".parse::<IpAddr>().unwrap()),
        client_cert: None,
    }
}

/// A request that presents no credential at all.
fn bare<'a>() -> RequestFacts<'a> {
    RequestFacts {
        authorization: &[],
        client_ip: Some("10.0.0.7".parse::<IpAddr>().unwrap()),
        client_cert: None,
    }
}

fn ids(list: &[&str]) -> Vec<String> {
    list.iter().map(|s| s.to_string()).collect()
}

fn identity(subject: &str) -> gateway_policy::Identity {
    IdentityRules::for_introspection(None)
        .extract("intro", subject.into(), &Map::new())
        .unwrap()
}

#[test]
fn a_route_with_an_introspection_policy_is_refused_unless_the_runtime_supplied_an_identity() {
    let set = PolicySet::new(&[introspection(json!({}))]);
    let bound = ids(&["intro"]);
    let refused = set.decide(&bound, facts(), now());
    assert_eq!(refused.rejection, Some(Rejection::IntrospectionUnavailable));
    assert!(refused.identity.is_none());
    let alice = Bearer::Verified(Box::new(identity("alice")));
    let allowed = set.decide_with_keys_and_bearer(&bound, facts(), &[], Some(&alice), now());
    assert_eq!(allowed.rejection, None);
    assert_eq!(
        allowed.identity.unwrap().consumer.as_deref(),
        Some("introspection:alice")
    );
}

#[test]
fn a_credential_that_was_not_presented_is_missing_and_one_that_failed_keeps_its_refusal() {
    // Spec 7.2: an absent credential leaves the request to the route's other authenticators;
    // a route whose only authenticator is the introspection policy has none, so it is 401
    // `missing`. A credential that was presented and refused is refused as it failed.
    let set = PolicySet::new(&[introspection(json!({}))]);
    let bound = ids(&["intro"]);
    let absent = set.decide_with_keys_and_bearer(&bound, bare(), &[], Some(&Bearer::Absent), now());
    assert_eq!(absent.rejection, Some(Rejection::MissingToken));
    for failure in [
        Rejection::MalformedToken,
        Rejection::InactiveToken,
        Rejection::InvalidIdentity,
        Rejection::IntrospectionUnavailable,
        Rejection::IntrospectionLimited {
            retry_after_secs: 7,
        },
    ] {
        let refused = set.decide_with_keys_and_bearer(
            &bound,
            facts(),
            &[],
            Some(&Bearer::Failed(failure)),
            now(),
        );
        assert_eq!(refused.rejection, Some(failure));
        assert!(refused.identity.is_none());
    }
}

#[test]
fn the_policy_a_route_binds_is_found_and_other_routes_have_none() {
    let set = PolicySet::new(&[introspection(json!({})), jwt(None, None)]);
    assert_eq!(
        set.introspection_for(&ids(&["intro"])).unwrap().policy_id(),
        "intro"
    );
    assert!(set.introspection_for(&ids(&["jwt"])).is_none());
    assert!(set.introspection_for(&ids(&[])).is_none());
    assert_eq!(set.introspections().len(), 1);
}

#[test]
fn an_unchanged_introspection_policy_keeps_its_cache_and_a_changed_one_starts_fresh() {
    let first = PolicySet::new(&[introspection(json!({}))]);
    let (same, resets) = PolicySet::carry_over(&[introspection(json!({}))], Some(&first));
    assert!(resets.is_empty());
    assert!(Arc::ptr_eq(
        &first.introspection_for(&ids(&["intro"])).unwrap(),
        &same.introspection_for(&ids(&["intro"])).unwrap()
    ));
    let (changed, resets) = PolicySet::carry_over(
        &[introspection(json!({"cache_ttl_seconds": 10}))],
        Some(&first),
    );
    assert_eq!(
        resets,
        [StateReset {
            kind: "introspection",
            policy_id: "intro".into()
        }]
    );
    assert!(!Arc::ptr_eq(
        &first.introspection_for(&ids(&["intro"])).unwrap(),
        &changed.introspection_for(&ids(&["intro"])).unwrap()
    ));
}

#[test]
fn a_changed_token_profile_updates_the_rules_and_keeps_the_jwks_cache() {
    let first = PolicySet::new(&[jwt(None, None)]);
    let cache = Arc::clone(&first.jwks_sources()[0].cache);
    let required = vec![ClaimMatch {
        name: "token_use".into(),
        one_of: vec!["access".into()],
    }];
    for next in [
        jwt(Some(TokenProfile::Rfc9068), None),
        jwt(None, Some(required)),
    ] {
        let (second, resets) = PolicySet::carry_over(&[next], Some(&first));
        assert!(resets.is_empty(), "{resets:?}");
        assert!(Arc::ptr_eq(&cache, &second.jwks_sources()[0].cache));
        assert_ne!(first.fingerprint("jwt"), second.fingerprint("jwt"));
    }
}

fn no_header<'a>() -> RequestFacts<'a> {
    RequestFacts {
        authorization: &[],
        client_ip: None,
        client_cert: None,
    }
}

fn presented<'a>(values: &'a [&'a str]) -> RequestFacts<'a> {
    RequestFacts {
        authorization: values,
        client_ip: None,
        client_cert: None,
    }
}

#[test]
fn without_an_answer_a_request_that_presents_no_bearer_is_missing_not_unavailable() {
    let set = PolicySet::new(&[introspection(json!({}))]);
    let bound = ids(&["intro"]);
    for values in [&[][..], &["Basic YTpi"]] {
        let refused = set.decide(&bound, presented(values), now());
        assert_eq!(
            refused.rejection,
            Some(Rejection::MissingToken),
            "{values:?}"
        );
    }
    assert_eq!(
        set.decide(&bound, no_header(), now()).rejection,
        Some(Rejection::MissingToken)
    );
    // A Bearer credential that is malformed was presented all the same.
    for values in [
        &["Bearer"][..],
        &["Bearer a", "Bearer b"],
        &["\tBearer abc"],
    ] {
        let refused = set.decide(&bound, presented(values), now());
        assert_eq!(
            refused.rejection,
            Some(Rejection::IntrospectionUnavailable),
            "{values:?}"
        );
    }
}

#[test]
fn the_authenticator_of_an_introspection_decision_is_named_for_the_log_and_the_metric() {
    let set = PolicySet::new(&[introspection(json!({}))]);
    let bound = ids(&["intro"]);
    let named = |attempt: Option<gateway_policy::Attempt>| attempt.map(|a| (a.policy_id, a.method));
    let alice = Bearer::Verified(Box::new(identity("alice")));
    let verified = set.decide_with_keys_and_bearer(&bound, facts(), &[], Some(&alice), now());
    assert_eq!(
        named(verified.attempt),
        Some(("intro".to_string(), AuthMethod::Introspection))
    );
    for bearer in [Bearer::Absent, Bearer::Failed(Rejection::InactiveToken)] {
        let refused = set.decide_with_keys_and_bearer(&bound, bare(), &[], Some(&bearer), now());
        assert_eq!(
            named(refused.attempt),
            Some(("intro".to_string(), AuthMethod::Introspection)),
            "{bearer:?}"
        );
    }
}

#[test]
fn the_authorization_header_is_dropped_unless_the_policy_forwards_it() {
    let bound = ids(&["intro"]);
    let drop = |extra: serde_json::Value| {
        let set = PolicySet::new(&[introspection(extra)]);
        // The identity comes from the policy's own rules, which carry `forward_credential`.
        let body = json!({
            "active": true, "iss": "https://idp.example.test", "aud": "orders", "sub": "alice",
            "exp": NOW + 300
        });
        let verdict = set
            .introspection_for(&bound)
            .unwrap()
            .read(&serde_json::to_vec(&body).unwrap(), now().wall)
            .unwrap();
        let Verdict::Active { identity, .. } = verdict else {
            panic!("expected an active answer");
        };
        let bearer = Bearer::Verified(Box::new(identity));
        let evaluation =
            set.decide_with_keys_and_bearer(&bound, facts(), &[], Some(&bearer), now());
        assert_eq!(evaluation.rejection, None);
        evaluation.drop_authorization
    };
    assert!(drop(json!({"forward_credential": false})));
    assert!(!drop(json!({"forward_credential": true})));
    assert!(!drop(json!({})));
}

#[test]
fn a_route_with_an_introspection_policy_challenges_with_bearer() {
    let set = PolicySet::new(&[introspection(json!({}))]);
    let bound = ids(&["intro"]);
    assert_eq!(
        set.response_headers(&bound, Rejection::MissingToken),
        [("www-authenticate", "Bearer".to_string())]
    );
    assert_eq!(
        set.response_headers(&bound, Rejection::InactiveToken),
        [(
            "www-authenticate",
            "Bearer error=\"invalid_token\"".to_string()
        )]
    );
}

#[test]
fn each_new_refusal_has_its_status_code_headers_and_log_reason() {
    let cases = [
        (
            Rejection::MalformedToken,
            401,
            "unauthorized",
            Some("malformed"),
        ),
        (
            Rejection::InactiveToken,
            401,
            "unauthorized",
            Some("inactive"),
        ),
        (
            Rejection::IntrospectionUnavailable,
            503,
            "introspection_unavailable",
            Some("unavailable"),
        ),
        (
            Rejection::IntrospectionLimited {
                retry_after_secs: 7,
            },
            429,
            "rate_limited",
            Some("limited"),
        ),
    ];
    for (rejection, status, code, reason) in cases {
        assert_eq!(rejection.status(), status, "{rejection:?}");
        assert_eq!(rejection.code(), code, "{rejection:?}");
        assert_eq!(rejection.auth_reason(), reason, "{rejection:?}");
    }
    let challenge = [(
        "www-authenticate",
        "Bearer error=\"invalid_token\"".to_string(),
    )];
    assert_eq!(Rejection::MalformedToken.headers(), challenge);
    assert_eq!(Rejection::InactiveToken.headers(), challenge);
    assert!(Rejection::IntrospectionUnavailable.headers().is_empty());
    assert_eq!(
        Rejection::IntrospectionLimited {
            retry_after_secs: 7
        }
        .headers(),
        [("retry-after", "7".to_string())]
    );
}
