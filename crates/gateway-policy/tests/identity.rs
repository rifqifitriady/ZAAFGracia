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
        forward_credential: None,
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
    let t0 = Instant::now();
    let set = PolicySet::new(&[jwt(identity)]);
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

    // A change of what decides the keys still resets them.
    let mut moved = base;
    moved.audience = "billing".into();
    let (_, resets) = PolicySet::carry_over(&[Policy::Jwt(moved)], Some(&second));
    assert_eq!(resets.len(), 1);
}
