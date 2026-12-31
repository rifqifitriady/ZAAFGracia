//! A route's `client_cert` policy through `PolicySet`: the order of the
//! steps, and what happens when a route binds another authenticator.

mod common;

use std::sync::Arc;
use std::sync::atomic::AtomicU64;
use std::time::{Duration, Instant, UNIX_EPOCH};

use gateway_config::Policy;
use gateway_policy::{
    AuthMethod, ClientCertEvidence, ClientCertInfo, ClientCertReason, KeySet, MAX_TOKEN_BYTES, Now,
    PolicySet, Rejection, RequestFacts, TrustStamp, UNREADABLE_BEARER, authorization_text,
};
use openssl::pkey::{PKey, Private};
use serde_json::json;

const NOW: u64 = 1_800_000_000;
const CERT: &str = "aaaaaaaaaaaaaaaabbbbbbbbbbbbbbbbccccccccccccccccdddddddddddddddd";
const KEY: &str = "1111111111111111222222222222222233333333333333334444444444444444";

fn policies() -> Vec<Policy> {
    serde_json::from_value(json!([
        {"id": "mtls", "kind": "client_cert", "mappings": [
            {"spki_sha256": KEY, "consumer": "orders", "scopes": ["orders:read"]}]},
        {"id": "authz", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}},
        {"id": "limit", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 1, "key": "consumer"},
        {"id": "other", "kind": "jwt", "algorithm": "RS256", "issuer": "https://i.example.test",
         "audience": "a", "jwks_url": "https://i.example.test/jwks", "refresh_seconds": 300,
         "max_stale_seconds": 900, "clock_skew_seconds": 30},
        {"id": "other_private", "kind": "jwt", "algorithm": "RS256", "issuer": "https://i.example.test",
         "audience": "a", "jwks_url": "https://i.example.test/jwks", "refresh_seconds": 300,
         "max_stale_seconds": 900, "clock_skew_seconds": 30, "forward_credential": false},
        {"id": "mtls_revoked", "kind": "client_cert", "revoked": [{"cert_sha256": CERT}],
         "mappings": [{"spki_sha256": KEY, "consumer": "orders"}]},
        {"id": "mtls_other", "kind": "client_cert", "mappings": [
            {"spki_sha256": "9999999999999999999999999999999999999999999999999999999999999999",
             "consumer": "billing"}]}
    ]))
    .expect("policies")
}

fn cert(not_after: u64) -> ClientCertEvidence {
    ClientCertEvidence::Verified(ClientCertInfo {
        cert_sha256: CERT.into(),
        spki_sha256: KEY.into(),
        san_uris: Vec::new(),
        san_dns: Vec::new(),
        not_after_unix: not_after as i64,
        trust: TrustStamp {
            verified_under: 3,
            current: Arc::new(AtomicU64::new(3)),
        },
    })
}

fn run(
    set: &PolicySet,
    ids: &[&str],
    evidence: Option<&ClientCertEvidence>,
    auth: &[&str],
) -> gateway_policy::Evaluation {
    let ids: Vec<String> = ids.iter().map(|s| s.to_string()).collect();
    set.decide(
        &ids,
        RequestFacts {
            authorization: auth,
            client_ip: None,
            client_cert: evidence,
        },
        Now {
            monotonic: Instant::now(),
            wall: UNIX_EPOCH + Duration::from_secs(NOW),
        },
    )
}

#[test]
fn a_mapped_certificate_passes_authorization_and_gets_a_bucket_of_its_consumer() {
    let set = PolicySet::new(&policies());
    let evidence = cert(NOW + 60);
    let first = run(&set, &["mtls", "authz", "limit"], Some(&evidence), &[]);
    assert_eq!(first.rejection, None);
    let identity = first.identity.expect("an identity");
    assert_eq!(identity.method, AuthMethod::ClientCert);
    assert_eq!(identity.consumer.as_deref(), Some("client_cert:orders"));
    // The bucket holds one token: the second request is limited.
    let second = run(&set, &["mtls", "authz", "limit"], Some(&evidence), &[]);
    assert!(matches!(
        second.rejection,
        Some(Rejection::RateLimited { .. })
    ));
}

#[test]
fn no_certificate_is_a_401_with_its_own_reason_and_no_challenge() {
    let set = PolicySet::new(&policies());
    let refused = run(&set, &["mtls"], None, &[]).rejection.expect("refused");
    assert_eq!(refused, Rejection::ClientCert(ClientCertReason::Missing));
    assert_eq!((refused.status(), refused.code()), (401, "unauthorized"));
    assert!(refused.headers().is_empty());
}

#[test]
fn an_expired_certificate_is_refused_before_authorization_is_looked_at() {
    let set = PolicySet::new(&policies());
    let evidence = cert(NOW);
    let found = run(&set, &["mtls", "authz"], Some(&evidence), &[]);
    assert_eq!(
        found.rejection,
        Some(Rejection::ClientCert(ClientCertReason::Expired))
    );
    assert_eq!(found.identity, None);
}

#[test]
fn a_certificate_beside_a_jwt_policy_is_enough_when_no_token_is_sent() {
    let set = PolicySet::new(&policies());
    let evidence = cert(NOW + 60);
    let found = run(&set, &["other", "mtls"], Some(&evidence), &[]);
    assert_eq!(found.rejection, None);
    assert_eq!(
        found.identity.expect("identity").method,
        AuthMethod::ClientCert
    );
}

#[test]
fn a_wrong_certificate_is_not_hidden_by_a_missing_token_and_a_missing_one_needs_another_credential()
{
    let set = PolicySet::new(&policies());
    let expired = cert(NOW);
    assert_eq!(
        run(&set, &["other", "mtls"], Some(&expired), &[]).rejection,
        Some(Rejection::ClientCert(ClientCertReason::Expired))
    );
    // Neither credential is presented: the JWT refusal, which carries the challenge.
    assert_eq!(
        run(&set, &["other", "mtls"], None, &[]).rejection,
        Some(Rejection::MissingToken)
    );
}

#[test]
fn with_nothing_presented_the_challenge_of_the_other_method_is_sent_in_either_order() {
    let set = PolicySet::new(&policies());
    for order in [["other", "mtls"], ["mtls", "other"]] {
        let refused = run(&set, &order, None, &[]).rejection.expect("refused");
        assert_eq!(refused, Rejection::MissingToken, "{order:?}");
        assert_eq!(refused.status(), 401, "{order:?}");
        assert_eq!(
            refused.headers(),
            vec![("www-authenticate", "Bearer".to_string())],
            "{order:?}"
        );
    }
    // A route that binds the certificate alone has no challenge to send.
    let alone = run(&set, &["mtls"], None, &[]).rejection.expect("refused");
    assert_eq!(alone, Rejection::ClientCert(ClientCertReason::Missing));
    assert!(alone.headers().is_empty());
}

#[test]
fn a_certificate_that_is_present_and_wrong_is_refused_in_either_order() {
    let set = PolicySet::new(&policies());
    let expired = cert(NOW);
    for order in [["other", "mtls"], ["mtls", "other"]] {
        let refused = run(&set, &order, Some(&expired), &[]);
        assert_eq!(
            refused.rejection,
            Some(Rejection::ClientCert(ClientCertReason::Expired)),
            "{order:?}"
        );
        assert_eq!(refused.identity, None, "{order:?}");
    }
}

/// The policies with their JWKS loaded from `key`, as a running gateway holds
/// them after the first fetch.
fn keyed(key: &PKey<Private>) -> PolicySet {
    let set = PolicySet::new(&policies());
    for source in set.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(key, "k1")])).unwrap();
        source.cache.store(keys, Instant::now());
    }
    set
}

fn bearer(key: &PKey<Private>, exp: u64) -> String {
    let claims = json!({"iss": "https://i.example.test", "aud": "a", "sub": "alice", "exp": exp});
    let header = json!({"alg": "RS256", "kid": "k1"});
    format!("Bearer {}", common::sign(&header, &claims, key))
}

const ORDERS: [[&str; 2]; 2] = [["other", "mtls"], ["mtls", "other"]];

#[test]
fn a_valid_certificate_does_not_hide_a_token_that_is_present_and_wrong() {
    let key = common::rsa_key(2048);
    let set = keyed(&key);
    let evidence = cert(NOW + 60);
    let stranger = common::rsa_key(2048);
    let forged = bearer(&stranger, NOW + 300);
    let expired = bearer(&key, NOW - 600);
    for order in ORDERS {
        for token in [forged.as_str(), expired.as_str(), "Bearer not.a.token"] {
            let refused = run(&set, &order, Some(&evidence), &[token]);
            assert_eq!(
                refused.rejection,
                Some(Rejection::InvalidToken),
                "{order:?}"
            );
            assert_eq!(refused.identity, None, "{order:?}");
            assert_eq!(refused.rejection.unwrap().status(), 401, "{order:?}");
        }
    }
}

#[test]
fn a_bearer_credential_that_cannot_be_read_is_presented_and_refused_beside_a_valid_certificate() {
    let key = common::rsa_key(2048);
    let set = keyed(&key);
    let evidence = cert(NOW + 60);
    let good = bearer(&key, NOW + 300);
    let oversize = format!("Bearer {}", "a".repeat(MAX_TOKEN_BYTES + 1));
    let unreadable = authorization_text(b"Bearer caf\xc3\xa9");
    assert_eq!(unreadable, UNREADABLE_BEARER);
    for raw in [
        &b" Bearer caf\xc3\xa9"[..],
        b"\tBearer caf\xc3\xa9",
        b" \t Bearer caf\xc3\xa9",
    ] {
        assert_eq!(authorization_text(raw), UNREADABLE_BEARER, "{raw:?}");
    }
    // Another scheme with leading whitespace, or only whitespace, is still not Bearer.
    assert_eq!(authorization_text(b" Basic caf\xc3\xa9"), "");
    let leading_space = format!(" {good}");
    let leading_tab = format!("\t{good}");
    let leading_both = format!(" \t {good}");
    let leading_forged = format!(" {}", bearer(&common::rsa_key(2048), NOW + 300));
    let leading_unreadable = authorization_text(b" Bearer caf\xc3\xa9");
    let cases: Vec<(&str, Vec<&str>)> = vec![
        ("two headers", vec![good.as_str(), good.as_str()]),
        (
            "two headers, one other scheme",
            vec![good.as_str(), "Basic abc"],
        ),
        ("a space in the token", vec!["Bearer abc def"]),
        ("a bad character", vec!["Bearer abc!def"]),
        ("trailing space", vec!["Bearer abc "]),
        ("an empty token", vec!["Bearer "]),
        ("no token at all", vec!["Bearer"]),
        ("over the size limit", vec![oversize.as_str()]),
        ("not visible ASCII", vec![unreadable]),
        ("leading space", vec![leading_space.as_str()]),
        ("leading tab", vec![leading_tab.as_str()]),
        ("leading space and tab", vec![leading_both.as_str()]),
        ("leading space, forged token", vec![leading_forged.as_str()]),
        ("leading space, not visible ASCII", vec![leading_unreadable]),
    ];
    for order in ORDERS {
        for (name, auth) in &cases {
            let refused = run(&set, &order, Some(&evidence), auth);
            assert_eq!(
                refused.rejection,
                Some(Rejection::InvalidToken),
                "{name} {order:?}"
            );
            assert_eq!(refused.identity, None, "{name} {order:?}");
            assert!(!refused.drop_authorization, "{name} {order:?}");
        }
    }
}

#[test]
fn another_scheme_is_not_a_bearer_credential_and_a_valid_certificate_admits_it() {
    let key = common::rsa_key(2048);
    let set = keyed(&key);
    let evidence = cert(NOW + 60);
    for order in ORDERS {
        for auth in [
            &["Basic dXNlcjpwYXNz"][..],
            &[" Basic dXNlcjpwYXNz"][..],
            &[""][..],
            &[" \t"][..],
        ] {
            let found = run(&set, &order, Some(&evidence), auth);
            assert_eq!(found.rejection, None, "{order:?}");
            assert_eq!(
                found.identity.expect("identity").method,
                AuthMethod::ClientCert
            );
        }
    }
}

#[test]
fn a_valid_token_alone_is_enough_in_either_order() {
    let key = common::rsa_key(2048);
    let set = keyed(&key);
    let token = bearer(&key, NOW + 300);
    for order in ORDERS {
        let found = run(&set, &order, None, &[token.as_str()]);
        assert_eq!(found.rejection, None, "{order:?}");
        let identity = found.identity.expect("identity");
        assert_eq!(identity.method, AuthMethod::Jwt, "{order:?}");
        assert_eq!(identity.subject, "alice");
    }
}

#[test]
fn a_valid_token_does_not_hide_a_certificate_that_is_present_and_wrong() {
    let key = common::rsa_key(2048);
    let set = keyed(&key);
    let token = bearer(&key, NOW + 300);
    let expired = cert(NOW);
    let wrong: [(&str, &ClientCertEvidence, ClientCertReason); 3] = [
        ("mtls", &expired, ClientCertReason::Expired),
        ("mtls_other", &cert(NOW + 60), ClientCertReason::Unmapped),
        ("mtls_revoked", &cert(NOW + 60), ClientCertReason::Revoked),
    ];
    for (policy, evidence, reason) in wrong {
        for order in [["other", policy], [policy, "other"]] {
            let refused = run(&set, &order, Some(evidence), &[token.as_str()]);
            assert_eq!(
                refused.rejection,
                Some(Rejection::ClientCert(reason)),
                "{order:?}"
            );
            assert_eq!(refused.identity, None, "{order:?}");
        }
    }
}

#[test]
fn a_token_policy_that_does_not_forward_drops_the_credential_whoever_the_identity_is() {
    let key = common::rsa_key(2048);
    let set = keyed(&key);
    let evidence = cert(NOW + 60);
    let token = bearer(&key, NOW + 300);
    for order in [["other_private", "mtls"], ["mtls", "other_private"]] {
        let found = run(&set, &order, Some(&evidence), &[token.as_str()]);
        assert_eq!(found.rejection, None, "{order:?}");
        // The certificate is the identity in one order, the token in the
        // other; the token still must not reach the upstream.
        assert!(found.identity.is_some(), "{order:?}");
        assert!(found.drop_authorization, "{order:?}");
        // The certificate alone carries no token to drop.
        let alone = run(&set, &order, Some(&evidence), &[]);
        assert!(!alone.drop_authorization, "{order:?}");
    }
    // A token policy that forwards leaves the header alone.
    let kept = run(&set, &["mtls", "other"], Some(&evidence), &[token.as_str()]);
    assert!(!kept.drop_authorization);
}

#[test]
fn a_certificate_verified_under_a_removed_trust_bundle_is_refused() {
    let set = PolicySet::new(&policies());
    let ClientCertEvidence::Verified(info) = cert(NOW + 60) else {
        unreachable!()
    };
    info.trust
        .current
        .store(4, std::sync::atomic::Ordering::Release);
    let evidence = ClientCertEvidence::Verified(info);
    for order in [["other", "mtls"], ["mtls", "other"]] {
        assert_eq!(
            run(&set, &order, Some(&evidence), &[]).rejection,
            Some(Rejection::ClientCert(ClientCertReason::Untrusted)),
            "{order:?}"
        );
    }
}

#[test]
fn a_route_that_binds_a_certificate_policy_and_receives_no_evidence_is_refused() {
    // The route is not left open because the evidence is absent: the policy
    // is enforced, not skipped.
    let set = PolicySet::new(&policies());
    let found = run(&set, &["mtls", "authz"], None, &[]);
    assert_eq!(
        found.rejection,
        Some(Rejection::ClientCert(ClientCertReason::Missing))
    );
    assert_eq!(found.identity, None);
}

// ---- A policy that names a key set -------------------------------------------------------------

mod dynamic {
    use super::*;
    use gateway_config::{CredentialSetDecl, CredentialSetKind, WhenStale};
    use gateway_policy::credential_set::{
        CertEntry, ConsumerRecord, Denied, FullSet, MatchKind, SetData,
    };
    use gateway_policy::registry::{CredentialRegistry, Fence};

    fn hex32(text: &str) -> [u8; 32] {
        let mut out = [0u8; 32];
        for (i, pair) in text.as_bytes().chunks(2).enumerate() {
            out[i] = u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap();
        }
        out
    }

    fn dynamic_policies() -> Vec<Policy> {
        serde_json::from_value(json!([
            {"id": "mtls", "kind": "client_cert", "credential_set": "partner-certs"},
            {"id": "authz", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}},
            {"id": "other", "kind": "jwt", "algorithm": "RS256", "issuer": "https://i.example.test",
             "audience": "a", "jwks_url": "https://i.example.test/jwks", "refresh_seconds": 300,
             "max_stale_seconds": 900, "clock_skew_seconds": 30},
            {"id": "key", "kind": "api_key", "credential_set": "partner-keys",
             "allow_any_authenticated": true}
        ]))
        .expect("policies")
    }

    fn decl(id: &str, kind: CredentialSetKind, accept_last_known: bool) -> CredentialSetDecl {
        CredentialSetDecl {
            id: id.into(),
            kind,
            max_stale_seconds: Some(120),
            when_stale: accept_last_known.then_some(WhenStale::AcceptLastKnown),
            stale_grace_seconds: Some(60),
        }
    }

    fn set_data(expires_at: i64) -> SetData {
        let mut data = SetData::client_cert();
        data.consumers.insert(
            Arc::from("orders"),
            ConsumerRecord::new("orders", "acme", vec!["orders:read".into()], vec![]),
        );
        let by_key = CertEntry::new(
            [1; 10],
            MatchKind::SpkiSha256,
            hex32(KEY).to_vec(),
            Arc::from("orders"),
            expires_at,
        )
        .unwrap();
        data.certs.insert(by_key.id, by_key);
        data
    }

    fn install(registry: &CredentialRegistry, data: SetData, at: Instant) {
        registry
            .channel("partner-certs")
            .apply_full(
                FullSet {
                    epoch: 1,
                    generation: 1,
                    issued_at: NOW as i64,
                    content_sha256: data.digest(),
                    data,
                },
                &mut |_: &Fence| true,
                at,
            )
            .unwrap();
    }

    fn policy_set(registry: &CredentialRegistry, accept_last_known: bool) -> PolicySet {
        PolicySet::carry_over_in(&dynamic_policies(), None, registry)
            .0
            .with_credential_sets(
                &[
                    decl(
                        "partner-certs",
                        CredentialSetKind::ClientCert,
                        accept_last_known,
                    ),
                    decl("partner-keys", CredentialSetKind::ApiKey, false),
                ],
                registry,
            )
    }

    fn at(t: Instant, offset: u64) -> Now {
        Now {
            monotonic: t + Duration::from_secs(offset),
            wall: UNIX_EPOCH + Duration::from_secs(NOW),
        }
    }

    fn decide(
        set: &PolicySet,
        ids: &[&str],
        evidence: Option<&ClientCertEvidence>,
        now: Now,
    ) -> gateway_policy::Evaluation {
        let ids: Vec<String> = ids.iter().map(|s| s.to_string()).collect();
        set.decide(
            &ids,
            RequestFacts {
                authorization: &[],
                client_ip: None,
                client_cert: evidence,
            },
            now,
        )
    }

    #[test]
    fn the_dynamic_and_the_static_form_give_the_same_identity() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        install(&registry, set_data(NOW as i64 + 600), t);
        let dynamic = policy_set(&registry, false);
        let statics = PolicySet::new(&policies());
        let evidence = cert(NOW + 60);
        let from_set = decide(&dynamic, &["mtls"], Some(&evidence), at(t, 1));
        let from_rows = run(&statics, &["mtls"], Some(&evidence), &[]);
        let (a, b) = (
            from_set.identity.expect("dynamic identity"),
            from_rows.identity.expect("static identity"),
        );
        assert_eq!((from_set.rejection, from_rows.rejection), (None, None));
        assert_eq!(a.method, AuthMethod::ClientCert);
        assert_eq!(a.consumer.as_deref(), Some("client_cert:orders"));
        assert_eq!(a.consumer, b.consumer);
        assert_eq!(a.subject, b.subject);
        assert_eq!(a.credential_id, b.credential_id);
        // The consumer's data comes from the set.
        assert_eq!(&*a.tenant, "acme");
        assert_eq!(&a.scopes[..], ["orders:read"]);
    }

    #[test]
    fn a_dynamic_set_before_the_first_full_set_is_503_credentials_unavailable() {
        let registry = CredentialRegistry::new();
        let set = policy_set(&registry, false);
        let evidence = cert(NOW + 60);
        let t = Instant::now();
        for presented in [Some(&evidence), None] {
            let refused = decide(&set, &["mtls"], presented, at(t, 0))
                .rejection
                .expect("refused");
            assert_eq!(refused, Rejection::CredentialsUnavailable);
            assert_eq!(
                (refused.status(), refused.code()),
                (503, "credentials_unavailable")
            );
            assert_eq!(refused.auth_reason(), Some("unavailable"));
        }
    }

    #[test]
    fn a_dynamic_set_that_is_stale_is_503_credentials_stale() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        install(&registry, set_data(NOW as i64 + 600), t);
        let set = policy_set(&registry, false);
        let evidence = cert(NOW + 60);
        // Fresh for 120 s: still served at 120, stale after.
        assert_eq!(
            decide(&set, &["mtls"], Some(&evidence), at(t, 120)).rejection,
            None
        );
        for presented in [Some(&evidence), None] {
            let refused = decide(&set, &["mtls"], presented, at(t, 121))
                .rejection
                .expect("refused");
            assert_eq!(refused, Rejection::CredentialsStale);
            assert_eq!(
                (refused.status(), refused.code()),
                (503, "credentials_stale")
            );
            assert_eq!(refused.auth_reason(), Some("stale_set"));
        }
    }

    #[test]
    fn a_certificate_is_never_an_identity_while_the_set_is_stale() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        install(&registry, set_data(NOW as i64 + 600), t);
        let set = policy_set(&registry, false);
        let evidence = cert(NOW + 60);
        // The row matches, and the 503 still wins; so it does over an expired
        // or an unmapped certificate, which the set could not have judged.
        let stale = decide(&set, &["mtls", "authz"], Some(&evidence), at(t, 500));
        assert_eq!(stale.rejection, Some(Rejection::CredentialsStale));
        assert_eq!(stale.identity, None);
        let expired = cert(NOW);
        assert_eq!(
            decide(&set, &["mtls"], Some(&expired), at(t, 500)).rejection,
            Some(Rejection::CredentialsStale)
        );
        // A certificate the handshake itself refused does not need the set.
        let untrusted = ClientCertEvidence::Refused(ClientCertReason::Untrusted);
        assert_eq!(
            decide(&set, &["mtls"], Some(&untrusted), at(t, 500)).rejection,
            Some(Rejection::ClientCert(ClientCertReason::Untrusted))
        );
    }

    /// A certificate the listener refused is refused for its own reason, a 401,
    /// whatever the set; the 503 is for a request with no certificate or one
    /// that passed the handshake.
    #[test]
    fn a_certificate_the_listener_refused_is_a_401_beside_a_pending_or_stale_set() {
        let t = Instant::now();
        for stale in [false, true] {
            let registry = CredentialRegistry::new();
            if stale {
                install(&registry, set_data(NOW as i64 + 600), t);
            }
            let set = policy_set(&registry, false);
            let now = at(t, if stale { 500 } else { 0 });
            for reason in [ClientCertReason::Untrusted, ClientCertReason::Malformed] {
                let refused = decide(
                    &set,
                    &["mtls"],
                    Some(&ClientCertEvidence::Refused(reason)),
                    now,
                )
                .rejection
                .expect("refused");
                assert_eq!(refused, Rejection::ClientCert(reason), "stale={stale}");
                assert_eq!(refused.status(), 401);
            }
            // One that passed the handshake and one that is absent: 503.
            for presented in [Some(&cert(NOW + 60)), None] {
                let refused = decide(&set, &["mtls"], presented, now)
                    .rejection
                    .expect("refused");
                assert_eq!(refused.status(), 503, "stale={stale}");
            }
        }
    }

    #[test]
    fn a_clock_before_the_epoch_never_makes_a_certificate_valid() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        install(&registry, set_data(NOW as i64 + 600), t);
        let set = policy_set(&registry, false);
        let mut now = at(t, 1);
        now.wall = UNIX_EPOCH - Duration::from_secs(5);
        assert_eq!(
            decide(&set, &["mtls"], Some(&cert(NOW + 60)), now).rejection,
            Some(Rejection::ClientCert(ClientCertReason::Expired))
        );
    }

    #[test]
    fn a_stale_set_accepted_under_accept_last_known_serves_and_is_counted() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        install(&registry, set_data(NOW as i64 + 600), t);
        let set = policy_set(&registry, true);
        let evidence = cert(NOW + 60);
        let served = decide(&set, &["mtls"], Some(&evidence), at(t, 150));
        assert_eq!(served.rejection, None);
        assert!(served.identity.is_some());
        assert_eq!(registry.channel("partner-certs").stale_accepts(), 1);
        // After the grace the 503 is back.
        assert_eq!(
            decide(&set, &["mtls"], Some(&evidence), at(t, 181)).rejection,
            Some(Rejection::CredentialsStale)
        );
    }

    #[test]
    fn a_fresh_set_gives_the_reasons_of_the_certificate_not_a_503() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        let mut data = set_data(NOW as i64 + 600);
        data.denied
            .insert(Denied::cert(hex32(CERT)), NOW as i64 + 900);
        install(&registry, data, t);
        let set = policy_set(&registry, false);
        // No certificate on a fresh set: `missing`, with no challenge.
        let missing = decide(&set, &["mtls"], None, at(t, 1))
            .rejection
            .expect("refused");
        assert_eq!(missing, Rejection::ClientCert(ClientCertReason::Missing));
        assert!(missing.headers().is_empty());
        // The deny list wins over the row that matches.
        assert_eq!(
            decide(&set, &["mtls"], Some(&cert(NOW + 60)), at(t, 1)).rejection,
            Some(Rejection::ClientCert(ClientCertReason::Revoked))
        );
        // Expiry is checked before the deny list, the entry's own end after.
        assert_eq!(
            decide(&set, &["mtls"], Some(&cert(NOW)), at(t, 1)).rejection,
            Some(Rejection::ClientCert(ClientCertReason::Expired))
        );
        let other_key = ClientCertEvidence::Verified(ClientCertInfo {
            cert_sha256: "e".repeat(64),
            spki_sha256: "f".repeat(64),
            san_uris: Vec::new(),
            san_dns: Vec::new(),
            not_after_unix: NOW as i64 + 60,
            trust: TrustStamp {
                verified_under: 3,
                current: Arc::new(AtomicU64::new(3)),
            },
        });
        assert_eq!(
            decide(&set, &["mtls"], Some(&other_key), at(t, 1)).rejection,
            Some(Rejection::ClientCert(ClientCertReason::Unmapped))
        );
        // A certificate whose entry ended: unmapped, not expired. The entry is
        // live at NOW and over 40 seconds later, while the certificate itself
        // still has an hour.
        let registry = CredentialRegistry::new();
        install(&registry, set_data(NOW as i64 + 30), t);
        let set = policy_set(&registry, false);
        let late = decide(&set, &["mtls"], Some(&cert(NOW + 3_600)), at(t, 1));
        assert_eq!(late.rejection, None, "the entry is live at NOW");
        let after_entry = Now {
            monotonic: t + Duration::from_secs(1),
            wall: UNIX_EPOCH + Duration::from_secs(NOW + 40),
        };
        assert_eq!(
            decide(&set, &["mtls"], Some(&cert(NOW + 3_600)), after_entry).rejection,
            Some(Rejection::ClientCert(ClientCertReason::Unmapped))
        );
    }

    fn info(change: impl FnOnce(&mut ClientCertInfo)) -> ClientCertEvidence {
        let ClientCertEvidence::Verified(mut info) = cert(NOW + 60) else {
            unreachable!()
        };
        change(&mut info);
        ClientCertEvidence::Verified(info)
    }

    /// The checks the set form runs before it looks at the set's rows, in the
    /// order of the static form: trust, then the SAN bound, then expiry, then
    /// the hashes. Each is refused on a fresh set, and the earlier one wins.
    #[test]
    fn the_dynamic_form_checks_trust_the_san_bound_and_the_hashes_before_the_rows() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        install(&registry, set_data(NOW as i64 + 600), t);
        let set = policy_set(&registry, false);
        let refused = |evidence: &ClientCertEvidence| {
            decide(&set, &["mtls"], Some(evidence), at(t, 1)).rejection
        };
        let reason = |reason| Some(Rejection::ClientCert(reason));
        let many = |n: usize| {
            (0..n)
                .map(|i| format!("spiffe://acme/{i}"))
                .collect::<Vec<_>>()
        };
        let too_many = many(gateway_policy::MAX_SANS + 1);

        // A certificate verified under a bundle that was replaced since, whose
        // row would match.
        let stale_stamp = info(|i| {
            i.trust = TrustStamp {
                verified_under: 3,
                current: Arc::new(AtomicU64::new(4)),
            };
        });
        assert_eq!(refused(&stale_stamp), reason(ClientCertReason::Untrusted));
        // Trust comes before the SAN bound, expiry and the hashes.
        let stale_and_more = info(|i| {
            i.trust = TrustStamp {
                verified_under: 3,
                current: Arc::new(AtomicU64::new(4)),
            };
            i.san_uris = too_many.clone();
            i.not_after_unix = NOW as i64;
            i.cert_sha256 = "not hex".into();
        });
        assert_eq!(
            refused(&stale_and_more),
            reason(ClientCertReason::Untrusted)
        );

        // The SAN bound: at the limit the certificate is read, one over it is
        // malformed, and that comes before expiry.
        let at_limit = info(|i| i.san_uris = many(gateway_policy::MAX_SANS));
        assert_eq!(refused(&at_limit), None);
        let over_limit = info(|i| i.san_uris = too_many.clone());
        assert_eq!(refused(&over_limit), reason(ClientCertReason::Malformed));
        let over_and_expired = info(|i| {
            i.san_dns = (0..=gateway_policy::MAX_SANS)
                .map(|n| format!("h{n}.example.test"))
                .collect();
            i.not_after_unix = NOW as i64;
        });
        assert_eq!(
            refused(&over_and_expired),
            reason(ClientCertReason::Malformed)
        );

        // A hash that is not 32 bytes of hex cannot be looked up in the deny
        // list or the set: malformed, never a match.
        for bad in ["not hex", &"a".repeat(62), &"a".repeat(66), &"g".repeat(64)] {
            let bad_cert = info(|i| i.cert_sha256 = bad.to_string());
            assert_eq!(
                refused(&bad_cert),
                reason(ClientCertReason::Malformed),
                "{bad}"
            );
            let bad_key = info(|i| i.spki_sha256 = bad.to_string());
            assert_eq!(
                refused(&bad_key),
                reason(ClientCertReason::Malformed),
                "{bad}"
            );
        }
        // Expiry still comes before the hashes.
        let expired_and_bad = info(|i| {
            i.not_after_unix = NOW as i64;
            i.cert_sha256 = "not hex".into();
        });
        assert_eq!(refused(&expired_and_bad), reason(ClientCertReason::Expired));
    }

    fn install_keys(registry: &CredentialRegistry, at: Instant) {
        let data = gateway_policy::credential_set::SetData::default();
        registry
            .channel("partner-keys")
            .apply_full(
                FullSet {
                    epoch: 1,
                    generation: 1,
                    issued_at: NOW as i64,
                    content_sha256: data.digest(),
                    data,
                },
                &mut |_: &Fence| true,
                at,
            )
            .unwrap();
    }

    /// The headers a client actually gets for this route: the key policy's
    /// own challenge, naming its header, and nothing for the certificate.
    fn assert_challenged_with_the_key_header(set: &PolicySet, order: &[&str], refused: Rejection) {
        let ids: Vec<String> = order.iter().map(|s| s.to_string()).collect();
        assert_eq!(
            set.response_headers(&ids, refused),
            vec![(
                "www-authenticate",
                "ApiKey header=\"x-api-key\"".to_string()
            )],
            "{order:?}"
        );
    }

    #[test]
    fn a_usable_key_set_keeps_a_missing_credential_a_401_beside_a_certificate_set_that_cannot_answer()
     {
        let t = Instant::now();
        for stale in [false, true] {
            let registry = CredentialRegistry::new();
            // Pending: the certificate set never arrives. Stale: it arrived
            // and the key set arrived later, so only the first has lapsed.
            if stale {
                install(&registry, set_data(NOW as i64 + 600), t);
            }
            install_keys(
                &registry,
                t + Duration::from_secs(if stale { 450 } else { 0 }),
            );
            let set = policy_set(&registry, false);
            let now = at(t, if stale { 500 } else { 0 });
            for order in [["key", "mtls"], ["mtls", "key"]] {
                let refused = decide(&set, &order, None, now).rejection.expect("refused");
                assert_eq!(refused, Rejection::MissingToken, "{order:?} stale={stale}");
                assert_eq!(refused.status(), 401);
                assert_challenged_with_the_key_header(&set, &order, refused);
            }
        }
    }

    #[test]
    fn a_usable_certificate_set_keeps_a_missing_credential_a_401_beside_a_key_set_that_cannot_answer()
     {
        let t = Instant::now();
        for stale in [false, true] {
            let registry = CredentialRegistry::new();
            // Pending: the key set never arrives. Stale: it arrived long
            // before the certificate set.
            if stale {
                install_keys(&registry, t);
                install(
                    &registry,
                    set_data(NOW as i64 + 600),
                    t + Duration::from_secs(450),
                );
            } else {
                install(&registry, set_data(NOW as i64 + 600), t);
            }
            let set = policy_set(&registry, false);
            let now = at(t, if stale { 500 } else { 0 });
            for order in [["key", "mtls"], ["mtls", "key"]] {
                let refused = decide(&set, &order, None, now).rejection.expect("refused");
                assert_eq!(refused, Rejection::MissingToken, "{order:?} stale={stale}");
                assert_eq!(refused.status(), 401);
                assert_challenged_with_the_key_header(&set, &order, refused);
            }
        }
    }

    #[test]
    fn a_route_whose_every_key_set_has_lapsed_is_a_503_with_nothing_presented() {
        let registry = CredentialRegistry::new();
        let t = Instant::now();
        install(&registry, set_data(NOW as i64 + 600), t);
        install_keys(&registry, t);
        let set = policy_set(&registry, false);
        for order in [["key", "mtls"], ["mtls", "key"]] {
            assert_eq!(
                decide(&set, &order, None, at(t, 500)).rejection,
                Some(Rejection::CredentialsStale),
                "{order:?}"
            );
        }
    }

    #[test]
    fn beside_another_authenticator_the_set_is_not_what_decides_a_missing_credential() {
        let registry = CredentialRegistry::new();
        let set = policy_set(&registry, false);
        let t = Instant::now();
        // The set has not arrived and a JWT policy is bound too: nothing
        // presented is the JWT challenge, as before.
        for order in [["other", "mtls"], ["mtls", "other"]] {
            assert_eq!(
                decide(&set, &order, None, at(t, 0)).rejection,
                Some(Rejection::MissingToken),
                "{order:?}"
            );
        }
        // A certificate that cannot be checked is still a 503, never an
        // identity, whatever else is bound.
        let evidence = cert(NOW + 60);
        assert_eq!(
            decide(&set, &["other", "mtls"], Some(&evidence), at(t, 0)).rejection,
            Some(Rejection::CredentialsUnavailable)
        );
        // Beside an API key policy whose set is missing too: 503 for both,
        // in either order of the policies.
        for order in [["mtls", "key"], ["key", "mtls"]] {
            assert_eq!(
                decide(&set, &order, None, at(t, 0)).rejection,
                Some(Rejection::CredentialsUnavailable),
                "{order:?}"
            );
        }
    }

    /// The dynamic policies and an `introspection` policy, as one route's state.
    fn with_introspection(registry: &CredentialRegistry) -> PolicySet {
        let mut policies = dynamic_policies();
        policies.push(
            serde_json::from_value(json!({
                "id": "intro", "kind": "introspection",
                "endpoint": "https://idp.example.test/introspect",
                "issuer": "https://idp.example.test", "audience": "orders",
                "client_auth": {"type": "bearer", "token_ref": "idp-token"}
            }))
            .expect("introspection policy"),
        );
        PolicySet::carry_over_in(&policies, None, registry)
            .0
            .with_credential_sets(
                &[
                    decl("partner-certs", CredentialSetKind::ClientCert, false),
                    decl("partner-keys", CredentialSetKind::ApiKey, false),
                ],
                registry,
            )
    }

    #[test]
    fn an_introspection_policy_beside_a_certificate_set_that_cannot_answer_keeps_the_bearer_401() {
        use gateway_policy::{Bearer, IdentityRules};
        let t = Instant::now();
        for stale in [false, true] {
            let registry = CredentialRegistry::new();
            // Pending: the certificate set never arrives. Stale: it arrived
            // long before the request.
            if stale {
                install(&registry, set_data(NOW as i64 + 600), t);
            }
            let set = with_introspection(&registry);
            let now = at(t, if stale { 500 } else { 0 });
            let facts = |authorization: &'static [&'static str]| RequestFacts {
                authorization,
                client_ip: None,
                client_cert: None,
            };
            for order in [["intro", "mtls"], ["mtls", "intro"]] {
                let ids: Vec<String> = order.iter().map(|s| s.to_string()).collect();
                // Nothing presented: the Bearer challenge, not a 503.
                let refused = set
                    .decide_with_keys_and_bearer(&ids, facts(&[]), &[], Some(&Bearer::Absent), now)
                    .rejection
                    .expect("refused");
                assert_eq!(refused, Rejection::MissingToken, "{order:?} stale={stale}");
                assert_eq!(refused.status(), 401);
                assert_eq!(
                    set.response_headers(&ids, refused),
                    vec![("www-authenticate", "Bearer".to_string())],
                    "{order:?} stale={stale}"
                );
                // An active token is served, whatever the certificate set.
                let alice = IdentityRules::for_introspection(None)
                    .extract("intro", "alice".into(), &serde_json::Map::new())
                    .unwrap();
                let served = set.decide_with_keys_and_bearer(
                    &ids,
                    facts(&["Bearer opaque"]),
                    &[],
                    Some(&Bearer::Verified(Box::new(alice))),
                    now,
                );
                assert_eq!(served.rejection, None, "{order:?} stale={stale}");
                let identity = served.identity.expect("identity");
                assert_eq!(identity.method, AuthMethod::Introspection);
                assert_eq!(identity.consumer.as_deref(), Some("introspection:alice"));
            }
        }
    }
}
