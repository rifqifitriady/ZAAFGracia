//! API keys through a `PolicySet`: what a route that binds an `api_key`
//! policy answers, alone and beside a JWT policy.

mod common;

use std::sync::Arc;
use std::time::{Duration, Instant, UNIX_EPOCH};

use gateway_config::{
    ApiKeyPolicy, AuthorizationPolicy, CredentialSetDecl, CredentialSetKind, IntrospectionPolicy,
    JwtAlgorithm, JwtPolicy, Policy, WhenStale,
};
use gateway_policy::api_key::{format_key, mac};
use gateway_policy::credential_set::{
    ConsumerRecord, CredentialRecord, FullSet, SetData, VerifierKey,
};
use gateway_policy::registry::{CredentialRegistry, Fence};
use gateway_policy::{
    AuthMethod, Bearer, Evaluation, IdentityRules, KeyHeader, KeyReason, KeySet, Now, PolicySet,
    Rejection, RequestFacts, UNREADABLE_BEARER, Verdict, authorization_text,
};

const NOW: u64 = 1_800_000_000;
const ID: [u8; 10] = [1; 10];
const SECRET: [u8; 32] = [5; 32];
const VERIFIER: [u8; 32] = [7; 32];

fn key_text() -> String {
    format_key(&ID, &SECRET)
}

fn policy(id: &str) -> Policy {
    Policy::ApiKey(ApiKeyPolicy {
        id: id.into(),
        credential_set: "partners".into(),
        header: None,
        forward_credential: None,
        allow_any_authenticated: Some(true),
        identity: None,
    })
}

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
        allow_any_authenticated: Some(true),
        forward_credential: None,
        token_profile: None,
        required_claims: None,
    })
}

fn decl(when_stale: Option<WhenStale>) -> CredentialSetDecl {
    CredentialSetDecl {
        id: "partners".into(),
        kind: CredentialSetKind::ApiKey,
        max_stale_seconds: Some(120),
        when_stale,
        stale_grace_seconds: Some(60),
    }
}

fn data(expires_at: i64) -> SetData {
    data_with_scopes(expires_at, vec!["orders:read".into()])
}

fn data_with_scopes(expires_at: i64, scopes: Vec<String>) -> SetData {
    let mut data = SetData::default();
    data.consumers.insert(
        Arc::from("acme"),
        ConsumerRecord::new("acme", "default", scopes, vec![]),
    );
    data.keys.insert(
        1,
        VerifierKey::new(1, VERIFIER.to_vec()).expect("a 32-byte key"),
    );
    data.credentials.insert(
        ID,
        CredentialRecord {
            lookup_id: ID,
            vk_version: 1,
            mac: mac(&VERIFIER, &ID, &SECRET),
            consumer: Arc::from("acme"),
            expires_at,
        },
    );
    data.tombstones.insert([9; 10], NOW as i64 + 1_000);
    data
}

fn install(registry: &CredentialRegistry, expires_at: i64, t: Instant) {
    install_data(registry, data(expires_at), t);
}

fn install_data(registry: &CredentialRegistry, data: SetData, t: Instant) {
    let full = FullSet {
        epoch: 1,
        generation: 1,
        issued_at: NOW as i64,
        content_sha256: data.digest(),
        data,
    };
    registry
        .channel("partners")
        .apply_full(full, &mut |_: &Fence| true, t)
        .unwrap();
}

fn set(
    registry: &CredentialRegistry,
    policies: &[Policy],
    when_stale: Option<WhenStale>,
) -> PolicySet {
    PolicySet::carry_over_in(policies, None, registry)
        .0
        .with_credential_sets(&[decl(when_stale)], registry)
}

fn at(t: Instant, offset: u64) -> Now {
    Now {
        monotonic: t + Duration::from_secs(offset),
        wall: UNIX_EPOCH + Duration::from_secs(NOW),
    }
}

fn ids(list: &[&str]) -> Vec<String> {
    list.iter().map(|s| s.to_string()).collect()
}

fn decide(set: &PolicySet, bound: &[&str], keys: &[&str], auth: &[&str], now: Now) -> Evaluation {
    let bound = ids(bound);
    let header = KeyHeader {
        name: "x-api-key",
        values: keys,
    };
    set.decide_with(
        &bound,
        RequestFacts {
            authorization: auth,
            client_ip: None,
            client_cert: None,
        },
        &[header],
        now,
    )
}

#[test]
fn a_valid_key_yields_the_consumer_identity() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = set(&registry, &[policy("key")], None);
    let key = key_text();
    let eval = decide(&set, &["key"], &[&key], &[], at(t, 1));
    assert_eq!(eval.rejection, None);
    let identity = eval.identity.unwrap();
    assert_eq!(identity.method, AuthMethod::ApiKey);
    assert_eq!(identity.consumer.as_deref(), Some("api_key:acme"));
    assert_eq!(&*identity.tenant, "default");
    assert_eq!(identity.scopes.as_ref(), ["orders:read".to_string()]);
    assert_eq!(identity.credential_id.as_deref().map(str::len), Some(16));
    assert!(
        !identity.forward_credential,
        "a key never reaches the upstream by default"
    );
    assert_eq!(identity.rate_limit_principal(), "api_key:acme");
    assert_eq!(eval.attempt.unwrap().policy_id, "key");
}

#[test]
fn every_failure_is_a_refusal_with_its_own_closed_reason() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = set(&registry, &[policy("key")], None);
    let reason = |keys: &[&str], offset_wall: bool| {
        let mut now = at(t, 1);
        if offset_wall {
            now.wall = UNIX_EPOCH + Duration::from_secs(NOW + 601);
        }
        decide(&set, &["key"], keys, &[], now).rejection
    };
    let wrong_secret = format_key(&ID, &[6; 32]);
    let unknown_id = format_key(&[2; 10], &SECRET);
    let revoked = format_key(&[9; 10], &SECRET);
    let good = key_text();
    assert_eq!(reason(&[], false), Some(Rejection::MissingToken));
    assert_eq!(
        reason(&["nonsense"], false),
        Some(Rejection::InvalidKey(KeyReason::Malformed))
    );
    assert_eq!(
        reason(&[&good, &good], false),
        Some(Rejection::InvalidKey(KeyReason::Malformed))
    );
    assert_eq!(
        reason(&[&wrong_secret], false),
        Some(Rejection::InvalidKey(KeyReason::Unknown))
    );
    assert_eq!(
        reason(&[&unknown_id], false),
        Some(Rejection::InvalidKey(KeyReason::Unknown))
    );
    assert_eq!(
        reason(&[&revoked], false),
        Some(Rejection::InvalidKey(KeyReason::Revoked))
    );
    assert_eq!(
        reason(&[&good], true),
        Some(Rejection::InvalidKey(KeyReason::Expired))
    );
    // All of them are the same 401.
    for r in [
        Rejection::InvalidKey(KeyReason::Unknown),
        Rejection::InvalidKey(KeyReason::Malformed),
        Rejection::MissingToken,
    ] {
        assert_eq!((r.status(), r.code()), (401, "unauthorized"));
    }
}

#[test]
fn a_key_in_the_wrong_header_is_not_presented() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = set(&registry, &[policy("key")], None);
    let bound = ids(&["key"]);
    let key = key_text();
    let other = KeyHeader {
        name: "x-other",
        values: &[&key],
    };
    let eval = set.decide_with(
        &bound,
        RequestFacts {
            authorization: &[],
            client_ip: None,
            client_cert: None,
        },
        &[other],
        at(t, 1),
    );
    assert_eq!(eval.rejection, Some(Rejection::MissingToken));
}

#[test]
fn the_challenge_names_the_header_never_a_value() {
    let registry = CredentialRegistry::new();
    let set = set(&registry, &[policy("key"), jwt_policy()], None);
    let both = ids(&["key", "jwt"]);
    assert_eq!(
        set.response_headers(&both, Rejection::MissingToken),
        [
            ("www-authenticate", "Bearer".to_string()),
            (
                "www-authenticate",
                "ApiKey header=\"x-api-key\"".to_string()
            )
        ]
    );
    assert_eq!(
        set.response_headers(&ids(&["key"]), Rejection::InvalidKey(KeyReason::Unknown)),
        [(
            "www-authenticate",
            "ApiKey header=\"x-api-key\"".to_string()
        )]
    );
    assert_eq!(
        set.response_headers(&ids(&["jwt"]), Rejection::MissingToken),
        [("www-authenticate", "Bearer".to_string())]
    );
    assert_eq!(set.api_key_headers(&both), ["x-api-key"]);
    assert_eq!(set.hidden_key_headers(&both), ["x-api-key"]);
}

#[test]
fn no_set_yet_is_503_and_a_stale_set_follows_the_posture() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    let rejecting = set(&registry, &[policy("key")], None);
    let key = key_text();
    assert_eq!(
        decide(&rejecting, &["key"], &[&key], &[], at(t, 1)).rejection,
        Some(Rejection::CredentialsUnavailable)
    );
    // No key presented on a route that binds only the key set: the set is
    // what is missing, so the answer is the 503, not a challenge.
    assert_eq!(
        decide(&rejecting, &["key"], &[], &[], at(t, 1)).rejection,
        Some(Rejection::CredentialsUnavailable)
    );
    install(&registry, NOW as i64 + 600, t);
    assert!(
        decide(&rejecting, &["key"], &[&key], &[], at(t, 100))
            .rejection
            .is_none()
    );
    assert_eq!(
        decide(&rejecting, &["key"], &[&key], &[], at(t, 121)).rejection,
        Some(Rejection::CredentialsStale)
    );
    assert_eq!(
        decide(&rejecting, &["key"], &[], &[], at(t, 121)).rejection,
        Some(Rejection::CredentialsStale),
        "no key on a stale, rejecting set"
    );
    // A fresh set with no key is the plain missing credential.
    assert_eq!(
        decide(&rejecting, &["key"], &[], &[], at(t, 100)).rejection,
        Some(Rejection::MissingToken)
    );
    assert_eq!(
        (
            Rejection::CredentialsStale.status(),
            Rejection::CredentialsStale.code()
        ),
        (503, "credentials_stale")
    );

    let lenient = set(
        &registry,
        &[policy("key")],
        Some(WhenStale::AcceptLastKnown),
    );
    assert!(
        decide(&lenient, &["key"], &[&key], &[], at(t, 121))
            .rejection
            .is_none()
    );
    assert_eq!(
        decide(&lenient, &["key"], &[&key], &[], at(t, 200)).rejection,
        Some(Rejection::CredentialsStale),
        "past max_stale plus the grace"
    );
    let status = lenient.credential_status(at(t, 121).monotonic);
    assert_eq!(status[0].state, "stale");
    assert_eq!(status[0].stale_accepts, 1);
}

#[test]
fn every_presented_credential_must_verify() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = set(&registry, &[policy("key"), jwt_policy()], None);
    let rsa = common::rsa_key(2048);
    for source in set.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(&rsa, "k1")])).unwrap();
        source.cache.store(keys, t);
    }
    let key = key_text();
    // A valid key alone: the identity is the key's.
    let eval = decide(&set, &["key", "jwt"], &[&key], &[], at(t, 1));
    assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
    // A valid key with a broken token is a refusal, not a fall-through.
    let eval = decide(
        &set,
        &["key", "jwt"],
        &[&key],
        &["Bearer not-a-token"],
        at(t, 1),
    );
    assert_eq!(eval.rejection, Some(Rejection::InvalidToken));
    assert!(eval.identity.is_none());
    // Nothing presented: one refusal, challenges for both methods.
    let eval = decide(&set, &["key", "jwt"], &[], &[], at(t, 1));
    assert_eq!(eval.rejection, Some(Rejection::MissingToken));
}

#[test]
fn a_route_with_another_authenticator_keeps_the_presence_rules_while_the_set_is_pending() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    let set = jwt_ready_set(&registry, t);
    // No set yet and nothing presented: the JWT method could still succeed,
    // so the request is the plain missing credential with both challenges.
    let eval = decide(&set, &["key", "jwt"], &[], &[], at(t, 1));
    assert_eq!(eval.rejection, Some(Rejection::MissingToken));
    // A key presented against the missing set is still the 503.
    let key = key_text();
    let eval = decide(&set, &["key", "jwt"], &[&key], &[], at(t, 1));
    assert_eq!(eval.rejection, Some(Rejection::CredentialsUnavailable));
}

#[test]
fn a_new_generation_shares_the_live_set() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    let first = set(&registry, &[policy("key")], None);
    install(&registry, NOW as i64 + 600, t);
    // The set arrived after the generation was prepared and is still seen.
    let key = key_text();
    assert!(
        decide(&first, &["key"], &[&key], &[], at(t, 1))
            .rejection
            .is_none()
    );
    let (second, _) = PolicySet::carry_over_in(&[policy("key")], Some(&first), &registry);
    let second = second.with_credential_sets(&[decl(None)], &registry);
    assert!(
        decide(&second, &["key"], &[&key], &[], at(t, 1))
            .rejection
            .is_none()
    );
}

fn jwt_ready_set(registry: &CredentialRegistry, t: Instant) -> PolicySet {
    let set = set(registry, &[policy("key"), jwt_policy()], None);
    let rsa = common::rsa_key(2048);
    for source in set.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(&rsa, "k1")])).unwrap();
        source.cache.store(keys, t);
    }
    set
}

#[test]
fn a_bearer_credential_that_is_malformed_repeated_or_too_long_is_refused_beside_a_valid_key() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = jwt_ready_set(&registry, t);
    let key = key_text();
    let too_long = format!("Bearer {}", "a".repeat(9000));
    let cases: [(&str, Vec<&str>); 3] = [
        ("a Bearer with no token", vec!["Bearer "]),
        ("two Authorization lines", vec!["Bearer a", "Bearer b"]),
        ("a token over the size limit", vec![too_long.as_str()]),
    ];
    for (what, auth) in cases {
        let eval = decide(&set, &["key", "jwt"], &[&key], &auth, at(t, 1));
        assert_eq!(eval.rejection, Some(Rejection::InvalidToken), "{what}");
        assert!(eval.identity.is_none(), "{what}");
    }
}

#[test]
fn another_scheme_or_an_empty_authorization_is_not_a_presented_token() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = jwt_ready_set(&registry, t);
    let key = key_text();
    for auth in [vec!["Basic dXNlcjpwYXNz"], vec![""], vec!["Digest abc"]] {
        let eval = decide(&set, &["key", "jwt"], &[&key], &auth, at(t, 1));
        assert_eq!(eval.rejection, None, "{auth:?}");
        assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
        assert!(
            !eval.drop_authorization,
            "a key identity never removes Authorization"
        );
    }
}

#[test]
fn a_tab_after_bearer_or_a_non_ascii_token_is_presented_and_refused_beside_a_valid_key() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = jwt_ready_set(&registry, t);
    let key = key_text();
    let high_byte = authorization_text(b"Bearer abc\x80def");
    let cases: [(&str, &str); 5] = [
        ("a tab after the scheme", "Bearer\tabc.def.ghi"),
        ("a tab and no token", "Bearer\t"),
        ("a lower-case scheme and a tab", "bearer\tabc.def.ghi"),
        ("a non-ASCII token byte", high_byte),
        (
            "a non-ASCII byte right after the scheme",
            authorization_text(b"Bearer \xc3\xa9"),
        ),
    ];
    for (what, value) in cases {
        let eval = decide(&set, &["key", "jwt"], &[&key], &[value], at(t, 1));
        assert_eq!(eval.rejection, Some(Rejection::InvalidToken), "{what}");
        assert!(eval.identity.is_none(), "{what}");
        assert!(!eval.drop_authorization, "{what}");
    }
}

#[test]
fn leading_spaces_and_tabs_before_bearer_are_presented_and_refused_beside_a_valid_key() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = jwt_ready_set(&registry, t);
    let key = key_text();
    // An upstream reads the value without its leading whitespace (HTTP/2 keeps
    // it on the wire), so a Bearer credential behind it must not read as
    // "no bearer presented" next to a valid key.
    let non_ascii = authorization_text(b" Bearer caf\xc3\xa9");
    let non_ascii_tab = authorization_text(b"\t Bearer caf\xc3\xa9");
    let cases: [(&str, &str); 8] = [
        ("a leading space and a token", " Bearer abc.def.ghi"),
        ("a leading tab and a token", "\tBearer abc.def.ghi"),
        (
            "a leading space and tab and a token",
            " \tBearer abc.def.ghi",
        ),
        (
            "a leading tab and space and a token",
            "\t Bearer abc.def.ghi",
        ),
        (
            "a leading space and a forged token",
            " Bearer forged.token.value",
        ),
        (
            "a leading tab and a forged token",
            "\tBearer forged.token.value",
        ),
        ("a leading space and a non-ASCII token", non_ascii),
        (
            "a leading tab and space and a non-ASCII token",
            non_ascii_tab,
        ),
    ];
    for order in [["key", "jwt"], ["jwt", "key"]] {
        for (what, value) in cases {
            let eval = decide(&set, &order, &[&key], &[value], at(t, 1));
            assert_eq!(
                eval.rejection,
                Some(Rejection::InvalidToken),
                "{what}, {order:?}"
            );
            assert!(eval.identity.is_none(), "{what}, {order:?}");
            assert!(!eval.drop_authorization, "{what}, {order:?}");
        }
    }
}

#[test]
fn leading_whitespace_before_another_scheme_or_nothing_is_still_not_a_bearer() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = jwt_ready_set(&registry, t);
    let key = key_text();
    // The converter skips leading spaces and tabs before it reads the scheme.
    assert_eq!(
        authorization_text(b" Bearer caf\xc3\xa9"),
        UNREADABLE_BEARER
    );
    assert_eq!(authorization_text(b"\t \tbearer \xff"), UNREADABLE_BEARER);
    assert_eq!(authorization_text(b" Basic caf\xc3\xa9"), "");
    assert_eq!(authorization_text(b" \t\xff"), "");
    assert_eq!(authorization_text(b" Bearer abc"), " Bearer abc");
    let unreadable_basic = authorization_text(b" Basic \xff");
    for value in [
        " Basic dXNlcjpwYXNz",
        "\tDigest abc",
        " \t",
        "  ",
        "\t",
        unreadable_basic,
    ] {
        let eval = decide(&set, &["key", "jwt"], &[&key], &[value], at(t, 1));
        assert_eq!(eval.rejection, None, "{value:?}");
        assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
    }
}

#[test]
fn a_non_ascii_authorization_value_beside_a_valid_key_is_refused_only_when_it_names_bearer() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = jwt_ready_set(&registry, t);
    let key = key_text();
    // The converter keeps readable values, marks an unreadable Bearer value
    // and leaves an unreadable value of another scheme as an empty header.
    assert_eq!(authorization_text(b"Bearer abc"), "Bearer abc");
    assert_eq!(authorization_text(b"Bearer\tabc"), "Bearer\tabc");
    assert_eq!(authorization_text(b"BEARER \xff"), UNREADABLE_BEARER);
    assert_eq!(authorization_text(b"Bearer\t\xff"), UNREADABLE_BEARER);
    assert_eq!(authorization_text(b"Bearer\xff"), "");
    assert_eq!(authorization_text(b"Basic \xff"), "");
    assert_eq!(authorization_text(b"\xff"), "");
    // Another scheme with a non-ASCII byte is not a Bearer credential.
    let other = authorization_text(b"Basic \xff");
    let eval = decide(&set, &["key", "jwt"], &[&key], &[other], at(t, 1));
    assert_eq!(eval.rejection, None);
    assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
    // A Bearer value with a non-ASCII byte is presented and refused.
    let unreadable = authorization_text(b"Bearer \xff");
    let eval = decide(&set, &["key", "jwt"], &[&key], &[unreadable], at(t, 1));
    assert_eq!(eval.rejection, Some(Rejection::InvalidToken));
    assert!(eval.identity.is_none());
}

#[test]
fn a_malformed_bearer_alone_on_a_token_route_is_refused_as_invalid() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = jwt_ready_set(&registry, t);
    for value in ["Bearer\tabc.def.ghi", UNREADABLE_BEARER] {
        let eval = decide(&set, &["jwt"], &[], &[value], at(t, 1));
        assert_eq!(eval.rejection, Some(Rejection::InvalidToken), "{value:?}");
    }
}

#[test]
fn key_headers_never_print_the_key() {
    let key = key_text();
    let secret = &key[key.len() - 52..];
    let values = [key.as_str()];
    let header = KeyHeader {
        name: "x-api-key",
        values: &values,
    };
    for printed in [format!("{header:?}"), format!("{header:#?}")] {
        assert!(!printed.contains(&key), "{printed}");
        assert!(!printed.contains(secret), "{printed}");
        assert!(printed.contains("x-api-key"), "{printed}");
    }
}

fn authorization(rule: &str, body: serde_json::Value) -> Policy {
    let mut doc = serde_json::json!({"id": "authz"});
    doc[rule] = body;
    Policy::Authorization(serde_json::from_value::<AuthorizationPolicy>(doc).expect("policy"))
}

#[test]
fn a_deny_rule_finds_a_scope_whatever_order_the_sender_listed_them_in() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    let scopes: Vec<String> = ["z:last", "orders:write", "m:middle", "a:first", "q:other"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    install_data(&registry, data_with_scopes(NOW as i64 + 600, scopes), t);
    let deny = authorization("deny", serde_json::json!({"scopes_any": ["orders:write"]}));
    let set = set(&registry, &[policy("key"), deny], None);
    let key = key_text();
    let eval = decide(&set, &["key", "authz"], &[&key], &[], at(t, 1));
    assert_eq!(eval.rejection, Some(Rejection::Forbidden));
    let require = authorization(
        "require",
        serde_json::json!({"scopes_all": ["a:first", "z:last"]}),
    );
    let set = self::set(&registry, &[policy("key"), require], None);
    let eval = decide(&set, &["key", "authz"], &[&key], &[], at(t, 1));
    assert_eq!(eval.rejection, None);
}

fn bearer(key: &openssl::pkey::PKey<openssl::pkey::Private>) -> String {
    let header = serde_json::json!({ "alg": "RS256", "kid": "k1" });
    let claims = serde_json::json!({
        "iss": "https://issuer.example.test", "aud": "orders", "sub": "alice", "exp": NOW + 300
    });
    format!("Bearer {}", common::sign(&header, &claims, key))
}

/// A set with a key policy and a JWT policy whose `forward_credential` is
/// `forward`, the key set loaded and the JWKS cached.
fn both(
    forward: Option<bool>,
    t: Instant,
) -> (PolicySet, openssl::pkey::PKey<openssl::pkey::Private>) {
    let registry = CredentialRegistry::new();
    install(&registry, NOW as i64 + 600, t);
    let mut jwt = jwt_policy();
    if let Policy::Jwt(j) = &mut jwt {
        j.forward_credential = forward;
    }
    let set = set(&registry, &[policy("key"), jwt], None);
    let rsa = common::rsa_key(2048);
    for source in set.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(&rsa, "k1")])).unwrap();
        source.cache.store(keys, t);
    }
    (set, rsa)
}

#[test]
fn the_authorization_header_goes_only_for_a_verified_token_whose_policy_says_so() {
    let t = Instant::now();
    let key = key_text();
    // A verified token, `forward_credential: false`: Authorization goes.
    let (set, rsa) = both(Some(false), t);
    let token = bearer(&rsa);
    let eval = decide(&set, &["key", "jwt"], &[], &[&token], at(t, 1));
    assert_eq!(eval.rejection, None);
    assert_eq!(eval.identity.unwrap().method, AuthMethod::Jwt);
    assert!(eval.drop_authorization);
    // The same token, with the default: it stays.
    let (set, rsa) = both(None, t);
    let token = bearer(&rsa);
    let eval = decide(&set, &["key", "jwt"], &[], &[&token], at(t, 1));
    assert!(!eval.drop_authorization);
    // A key alone, beside a JWT policy that would drop its credential: the
    // key is the credential and Authorization is not touched.
    let (set, _) = both(Some(false), t);
    let eval = decide(&set, &["key", "jwt"], &[&key], &[], at(t, 1));
    assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
    assert!(!eval.drop_authorization);
    // Both presented and verified, the key listed first: the identity is the
    // key's and the token's policy is still obeyed.
    let (set, rsa) = both(Some(false), t);
    let token = bearer(&rsa);
    let eval = decide(&set, &["key", "jwt"], &[&key], &[&token], at(t, 1));
    assert_eq!(eval.rejection, None);
    assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
    assert!(eval.drop_authorization);
}

#[test]
fn a_clock_before_the_epoch_never_makes_a_key_valid() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = set(&registry, &[policy("key")], None);
    let mut now = at(t, 1);
    now.wall = UNIX_EPOCH - Duration::from_secs(5);
    let key = key_text();
    assert_eq!(
        decide(&set, &["key"], &[&key], &[], now).rejection,
        Some(Rejection::InvalidKey(KeyReason::Expired))
    );
}

#[test]
fn a_repeated_header_entry_is_two_values_and_a_refusal() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let set = set(&registry, &[policy("key")], None);
    let bound = ids(&["key"]);
    let key = key_text();
    let one = [key.as_str()];
    let entries = [
        KeyHeader {
            name: "x-api-key",
            values: &one,
        },
        KeyHeader {
            name: "X-Api-Key",
            values: &one,
        },
    ];
    let eval = set.decide_with(
        &bound,
        RequestFacts {
            authorization: &[],
            client_ip: None,
            client_cert: None,
        },
        &entries,
        at(t, 1),
    );
    assert_eq!(
        eval.rejection,
        Some(Rejection::InvalidKey(KeyReason::Malformed))
    );
    assert!(eval.identity.is_none());
}

#[test]
fn the_access_log_reasons_are_the_closed_list() {
    let reasons = [
        (Rejection::MissingToken, Some("missing")),
        (
            Rejection::InvalidKey(KeyReason::Malformed),
            Some("malformed"),
        ),
        (Rejection::InvalidKey(KeyReason::Unknown), Some("unknown")),
        (Rejection::InvalidKey(KeyReason::Expired), Some("expired")),
        (Rejection::InvalidKey(KeyReason::Revoked), Some("revoked")),
        (
            Rejection::InvalidKey(KeyReason::Resurrected),
            Some("resurrected"),
        ),
        (Rejection::CredentialsUnavailable, Some("unavailable")),
        (Rejection::CredentialsStale, Some("stale_set")),
        (Rejection::Forbidden, None),
    ];
    for (rejection, reason) in reasons {
        assert_eq!(rejection.auth_reason(), reason, "{rejection:?}");
    }
    assert_eq!(
        (
            Rejection::CredentialsUnavailable.status(),
            Rejection::CredentialsUnavailable.code()
        ),
        (503, "credentials_unavailable")
    );
}

#[test]
fn only_an_accepted_key_counts_as_a_stale_accept() {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let lenient = set(
        &registry,
        &[policy("key")],
        Some(WhenStale::AcceptLastKnown),
    );
    let now = at(t, 121);
    let stale_accepts = || lenient.credential_status(now.monotonic)[0].stale_accepts;
    let wrong_secret = format_key(&ID, &[6; 32]);
    let unknown = format_key(&[2; 10], &SECRET);
    for (what, value) in [
        ("a value that is not a key", "not-a-key"),
        ("a wrong secret", wrong_secret.as_str()),
        ("an unknown key", unknown.as_str()),
    ] {
        let eval = decide(&lenient, &["key"], &[value], &[], now);
        assert!(
            matches!(eval.rejection, Some(Rejection::InvalidKey(_))),
            "{what}"
        );
        assert_eq!(stale_accepts(), 0, "{what} must not count");
    }
    let key = key_text();
    assert!(
        decide(&lenient, &["key"], &[&key], &[], now)
            .rejection
            .is_none()
    );
    assert_eq!(stale_accepts(), 1);
}

// A route that binds an `api_key` policy and an `introspection` policy.

fn introspection_policy(forward_credential: Option<bool>) -> Policy {
    let mut base = serde_json::json!({
        "id": "intro", "endpoint": "https://idp.example.test/introspect",
        "issuer": "https://idp.example.test", "audience": "orders",
        "client_auth": {"type": "bearer", "token_ref": "idp-token"},
        "allow_any_authenticated": true
    });
    if let Some(forward) = forward_credential {
        base["forward_credential"] = serde_json::json!(forward);
    }
    Policy::Introspection(serde_json::from_value::<IntrospectionPolicy>(base).unwrap())
}

fn verified_bearer() -> Bearer {
    let identity = IdentityRules::for_introspection(None)
        .extract("intro", "alice".into(), &serde_json::Map::new())
        .unwrap();
    Bearer::Verified(Box::new(identity))
}

/// What the policy itself makes of an active answer, so the identity carries
/// the policy's `forward_credential`.
fn bearer_read_by(set: &PolicySet) -> Bearer {
    let policy = set.introspection_for(&ids(&["intro"])).unwrap();
    let body = serde_json::to_vec(&serde_json::json!({
        "active": true, "iss": "https://idp.example.test", "aud": "orders",
        "sub": "alice", "exp": NOW + 300
    }))
    .unwrap();
    match policy
        .read(&body, UNIX_EPOCH + Duration::from_secs(NOW))
        .unwrap()
    {
        Verdict::Active { identity, .. } => Bearer::Verified(Box::new(identity)),
        other => panic!("an active answer was expected: {other:?}"),
    }
}

fn decide_with_answered_bearer(
    set: &PolicySet,
    bound: &[&str],
    keys: &[&str],
    authorization: &[&str],
    bearer: Option<&Bearer>,
    now: Now,
) -> Evaluation {
    let header = KeyHeader {
        name: "x-api-key",
        values: keys,
    };
    set.decide_with_keys_and_bearer(
        &ids(bound),
        RequestFacts {
            authorization,
            client_ip: None,
            client_cert: None,
        },
        &[header],
        bearer,
        now,
    )
}

const BOTH_ORDERS: [[&str; 2]; 2] = [["key", "intro"], ["intro", "key"]];

fn key_and_introspection(forward_credential: Option<bool>) -> (PolicySet, Instant) {
    let registry = CredentialRegistry::new();
    let t = Instant::now();
    install(&registry, NOW as i64 + 600, t);
    let policies = [policy("key"), introspection_policy(forward_credential)];
    (set(&registry, &policies, None), t)
}

#[test]
fn a_refused_bearer_refuses_the_request_beside_a_valid_key_in_either_order() {
    let (set, t) = key_and_introspection(None);
    let key = key_text();
    let refusals = [
        Rejection::InactiveToken,
        Rejection::MalformedToken,
        Rejection::IntrospectionUnavailable,
        Rejection::IntrospectionLimited {
            retry_after_secs: 3,
        },
    ];
    for order in BOTH_ORDERS {
        for refusal in refusals {
            let eval = decide_with_answered_bearer(
                &set,
                &order,
                &[&key],
                &["Bearer abc"],
                Some(&Bearer::Failed(refusal)),
                at(t, 0),
            );
            assert_eq!(eval.rejection, Some(refusal), "{order:?}");
            assert!(eval.identity.is_none(), "{order:?}");
            assert_eq!(
                eval.attempt.unwrap().method,
                AuthMethod::Introspection,
                "{order:?}"
            );
        }
    }
}

#[test]
fn a_bearer_the_runtime_did_not_answer_for_refuses_the_request_beside_a_valid_key() {
    let (set, t) = key_and_introspection(None);
    let key = key_text();
    for order in BOTH_ORDERS {
        // A well-formed and a malformed Bearer credential were presented.
        for header in ["Bearer abc", "Bearer a b"] {
            let eval =
                decide_with_answered_bearer(&set, &order, &[&key], &[header], None, at(t, 0));
            assert_eq!(
                eval.rejection,
                Some(Rejection::IntrospectionUnavailable),
                "{order:?} {header}"
            );
            assert!(eval.identity.is_none());
        }
        // No Bearer credential at all: the key is enough.
        let eval =
            decide_with_answered_bearer(&set, &order, &[&key], &["Basic YTpi"], None, at(t, 0));
        assert_eq!(eval.rejection, None, "{order:?}");
        assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
    }
}

#[test]
fn a_bearer_reported_absent_is_checked_against_the_headers() {
    let (set, t) = key_and_introspection(None);
    let key = key_text();
    for order in BOTH_ORDERS {
        let eval = decide_with_answered_bearer(
            &set,
            &order,
            &[&key],
            &[],
            Some(&Bearer::Absent),
            at(t, 0),
        );
        assert_eq!(eval.rejection, None, "{order:?}");
        assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
        // The headers do present a Bearer credential, whatever the runtime
        // says: a valid key beside it does not admit the request.
        for header in ["Bearer abc", "Bearer a b", UNREADABLE_BEARER] {
            let eval = decide_with_answered_bearer(
                &set,
                &order,
                &[&key],
                &[header],
                Some(&Bearer::Absent),
                at(t, 0),
            );
            assert_eq!(
                eval.rejection,
                Some(Rejection::IntrospectionUnavailable),
                "{order:?} {header}"
            );
            assert!(eval.identity.is_none(), "{order:?} {header}");
        }
        // Another scheme is not a Bearer credential.
        let eval = decide_with_answered_bearer(
            &set,
            &order,
            &[&key],
            &["Basic YTpi"],
            Some(&Bearer::Absent),
            at(t, 0),
        );
        assert_eq!(eval.rejection, None, "{order:?}");
    }
}

#[test]
fn a_wrong_key_refuses_the_request_beside_a_verified_bearer() {
    let (set, t) = key_and_introspection(None);
    let wrong = format_key(&ID, &[6; 32]);
    for order in BOTH_ORDERS {
        let eval = decide_with_answered_bearer(
            &set,
            &order,
            &[&wrong],
            &["Bearer abc"],
            Some(&verified_bearer()),
            at(t, 0),
        );
        assert!(
            matches!(eval.rejection, Some(Rejection::InvalidKey(_))),
            "{order:?}: {:?}",
            eval.rejection
        );
        assert!(eval.identity.is_none());
    }
}

#[test]
fn nothing_presented_on_a_route_with_a_key_and_a_bearer_policy_is_one_missing_credential() {
    let (set, t) = key_and_introspection(None);
    for order in BOTH_ORDERS {
        let eval = decide_with_answered_bearer(&set, &order, &[], &[], None, at(t, 0));
        assert_eq!(eval.rejection, Some(Rejection::MissingToken), "{order:?}");
        let eval =
            decide_with_answered_bearer(&set, &order, &[], &[], Some(&Bearer::Absent), at(t, 0));
        assert_eq!(eval.rejection, Some(Rejection::MissingToken), "{order:?}");
        let challenges = set.response_headers(&ids(&order), Rejection::MissingToken);
        assert_eq!(challenges.len(), 2, "{challenges:?}");
        assert!(challenges.contains(&("www-authenticate", "Bearer".to_string())));
        assert!(challenges.contains(&(
            "www-authenticate",
            "ApiKey header=\"x-api-key\"".to_string()
        )));
    }
}

#[test]
fn the_identity_is_the_first_verified_policy_and_the_header_goes_by_the_bearer_policy() {
    let (set, t) = key_and_introspection(Some(false));
    let key = key_text();
    let eval = decide_with_answered_bearer(
        &set,
        &["key", "intro"],
        &[&key],
        &["Bearer abc"],
        Some(&bearer_read_by(&set)),
        at(t, 0),
    );
    assert_eq!(eval.rejection, None);
    assert_eq!(eval.identity.unwrap().method, AuthMethod::ApiKey);
    assert!(
        eval.drop_authorization,
        "the introspection policy does not forward its credential"
    );
    let eval = decide_with_answered_bearer(
        &set,
        &["intro", "key"],
        &[&key],
        &["Bearer abc"],
        Some(&bearer_read_by(&set)),
        at(t, 0),
    );
    assert_eq!(eval.identity.unwrap().method, AuthMethod::Introspection);
}
