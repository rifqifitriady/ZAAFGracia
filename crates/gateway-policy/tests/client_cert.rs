//! A route's `client_cert` policy through `PolicySet`: the order of the
//! steps, and what happens when a route binds another authenticator.

use std::sync::Arc;
use std::sync::atomic::AtomicU64;
use std::time::{Duration, Instant, UNIX_EPOCH};

use gateway_config::Policy;
use gateway_policy::{
    AuthMethod, ClientCertEvidence, ClientCertInfo, ClientCertReason, Now, PolicySet, Rejection,
    RequestFacts, TrustStamp,
};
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
         "max_stale_seconds": 900, "clock_skew_seconds": 30}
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

#[test]
fn a_valid_certificate_does_not_hide_a_token_that_is_present_and_wrong() {
    let set = PolicySet::new(&policies());
    let evidence = cert(NOW + 60);
    for order in [["other", "mtls"], ["mtls", "other"]] {
        let refused = run(&set, &order, Some(&evidence), &["Bearer not.a.token"]);
        assert!(refused.rejection.is_some(), "{order:?}");
        assert_eq!(refused.identity, None, "{order:?}");
    }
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
