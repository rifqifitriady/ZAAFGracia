//! The parts of introspection that need no network (spec 6.3): the token
//! gate, the response checks, the identity, the cache and its bounds, the
//! in-flight bound and the miss limiter. Time is always passed in.

use std::net::IpAddr;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::IntrospectionPolicy;
use gateway_policy::{
    Admission, AuthMethod, Cached, Introspection, MAX_INTROSPECTION_TOKEN_BYTES, ResponseError,
    TokenRefusal, UNREADABLE_BEARER, Verdict, opaque_bearer,
};
use serde_json::{Value, json};

const NOW: u64 = 1_800_000_000;
const ISSUER: &str = "https://idp.example.test";

fn at(seconds: u64) -> SystemTime {
    UNIX_EPOCH + Duration::from_secs(seconds)
}

fn policy(extra: Value) -> IntrospectionPolicy {
    let mut base = json!({
        "id": "intro", "kind": "introspection", "endpoint": "https://idp.example.test/introspect",
        "issuer": ISSUER, "audience": "orders",
        "client_auth": {"type": "bearer", "token_ref": "idp-token"}
    });
    for (key, value) in extra.as_object().unwrap() {
        base[key] = value.clone();
    }
    base.as_object_mut().unwrap().remove("kind");
    serde_json::from_value(base).unwrap()
}

fn introspection(extra: Value) -> Introspection {
    Introspection::new(&policy(extra))
}

fn answer(extra: Value) -> Vec<u8> {
    let mut body = json!({
        "active": true, "iss": ISSUER, "aud": "orders", "sub": "alice",
        "exp": NOW + 300, "scope": "orders:read orders:write", "token_type": "Bearer"
    });
    for (key, value) in extra.as_object().unwrap() {
        if value.is_null() {
            body.as_object_mut().unwrap().remove(key);
        } else {
            body[key] = value.clone();
        }
    }
    serde_json::to_vec(&body).unwrap()
}

fn read(i: &Introspection, body: &[u8]) -> Verdict {
    i.read(body, at(NOW)).expect("an answer")
}

fn active(verdict: Verdict) -> (gateway_policy::Identity, Option<Duration>) {
    match verdict {
        Verdict::Active { identity, ttl } => (identity, ttl),
        other => panic!("expected active, got {other:?}"),
    }
}

// ---- the token gate -------------------------------------------------------

#[test]
fn a_bearer_token_in_the_b64token_grammar_up_to_4096_bytes_is_forwarded() {
    for ok in ["abc", "A-._~+/9", "abc==", "a=", &"a".repeat(4096)] {
        let header = format!("Bearer {ok}");
        assert_eq!(opaque_bearer(&[&header]), Ok(ok), "{ok:.20}");
    }
    assert_eq!(MAX_INTROSPECTION_TOKEN_BYTES, 4096);
    // The scheme is case-insensitive and extra spaces before the token are skipped.
    assert_eq!(opaque_bearer(&["bEaReR   abc"]), Ok("abc"));
}

#[test]
fn a_token_outside_the_grammar_or_over_the_limit_is_malformed() {
    let too_long = format!("Bearer {}", "a".repeat(4097));
    let bad = [
        too_long.as_str(),
        "Bearer a b",
        "Bearer =abc",
        "Bearer ===",
        "Bearer a=b",
        "Bearer a\u{e9}",
        "Bearer a,b",
        "Bearer a;b",
        "Bearer \"abc\"",
        "Bearer a%20b",
        "Bearer a\tb",
    ];
    for header in bad {
        assert_eq!(
            opaque_bearer(&[header]),
            Err(TokenRefusal::Malformed),
            "{header:.30}"
        );
    }
}

#[test]
fn no_bearer_credential_at_all_is_missing() {
    // Nothing was presented to this authenticator: no header, or one of another scheme.
    assert_eq!(opaque_bearer(&[]), Err(TokenRefusal::Missing));
    assert_eq!(opaque_bearer(&["Basic YTpi"]), Err(TokenRefusal::Missing));
    assert_eq!(opaque_bearer(&[""]), Err(TokenRefusal::Missing));
    assert_eq!(opaque_bearer(&["Bearerx abc"]), Err(TokenRefusal::Missing));
    assert_eq!(
        opaque_bearer(&[UNREADABLE_BEARER]),
        Err(TokenRefusal::Malformed)
    );
}

#[test]
fn a_bearer_credential_that_is_not_one_clean_line_was_presented_and_is_malformed() {
    // The rule of the `jwt` policy: a Bearer credential that is empty, sent on two lines or
    // written with a tab or a leading blank is presented and refused, never "not presented".
    for values in [
        &["Bearer"][..],
        &["Bearer "],
        &["Bearer    "],
        &["Bearer	abc"],
        &["	Bearer abc"],
        &[" Bearer abc"],
        &["Bearer a", "Bearer b"],
        &["Bearer a", "Basic YTpi"],
        &["Basic YTpi", "Bearer a"],
    ] {
        assert_eq!(
            opaque_bearer(values),
            Err(TokenRefusal::Malformed),
            "{values:?}"
        );
    }
}

// ---- the response ---------------------------------------------------------

#[test]
fn an_active_answer_for_this_issuer_and_audience_is_an_identity() {
    let i = introspection(json!({"identity": {}}));
    let (identity, ttl) = active(read(&i, &answer(json!({}))));
    assert_eq!(identity.method, AuthMethod::Introspection);
    assert_eq!(identity.subject, "alice");
    assert_eq!(identity.consumer.as_deref(), Some("introspection:alice"));
    assert_eq!(identity.policy_id, "intro");
    assert_eq!(&*identity.scopes, ["orders:read", "orders:write"]);
    // min(cache_ttl_seconds 30, exp - now 300)
    assert_eq!(ttl, Some(Duration::from_secs(30)));
}

#[test]
fn scopes_are_read_from_scope_only_by_default_not_scp() {
    let i = introspection(json!({"identity": {}}));
    let (identity, _) = active(read(&i, &answer(json!({"scope": null, "scp": ["x"]}))));
    assert!(identity.scopes.is_empty());
    let narrow = introspection(json!({"identity": {"scope_claims": ["scp"]}}));
    let (identity, _) = active(read(&narrow, &answer(json!({"scp": ["x"]}))));
    assert_eq!(&*identity.scopes, ["x"]);
}

#[test]
fn without_an_identity_block_nothing_but_the_subject_is_read() {
    let i = introspection(json!({}));
    let (identity, _) = active(read(&i, &answer(json!({}))));
    assert!(identity.scopes.is_empty() && identity.roles.is_empty());
    assert_eq!(identity.subject, "alice");
}

#[test]
fn the_ttl_is_the_smaller_of_the_setting_and_the_time_to_exp() {
    let i = introspection(json!({"cache_ttl_seconds": 300}));
    let (_, ttl) = active(read(&i, &answer(json!({"exp": NOW + 20}))));
    assert_eq!(ttl, Some(Duration::from_secs(20)));
    let (_, ttl) = active(read(&i, &answer(json!({"exp": NOW + 1000}))));
    assert_eq!(ttl, Some(Duration::from_secs(300)));
    // An exp too large for a Duration is the setting, not a panic.
    for exp in [
        json!(1e20),
        json!(1e300),
        json!(f64::MAX),
        json!(u64::MAX),
        serde_json::from_str("99999999999999999999").unwrap(),
    ] {
        let (_, ttl) = active(read(&i, &answer(json!({ "exp": exp }))));
        assert_eq!(ttl, Some(Duration::from_secs(300)), "exp {exp}");
    }
    // No exp: the answer serves this request only.
    let (_, ttl) = active(read(&i, &answer(json!({"exp": null}))));
    assert_eq!(ttl, None);
    // cache_ttl_seconds 0: never reused.
    let none = introspection(json!({"cache_ttl_seconds": 0}));
    let (_, ttl) = active(read(&none, &answer(json!({}))));
    assert_eq!(ttl, None);
}

#[test]
fn dates_of_any_size_are_judged_without_a_panic() {
    let i = introspection(json!({"cache_ttl_seconds": 300}));
    let huge = [
        json!(1e20),
        json!(1e300),
        json!(f64::MAX),
        serde_json::from_str("99999999999999999999").unwrap(),
    ];
    for value in huge {
        // Far in the future: not yet valid.
        for name in ["nbf", "iat"] {
            assert_eq!(
                read(&i, &answer(json!({ name: value }))),
                Verdict::Inactive,
                "{name} {value}"
            );
        }
        // Far in the past: already valid.
        let past = json!(-value.as_f64().unwrap());
        for name in ["nbf", "iat"] {
            let (_, ttl) = active(read(&i, &answer(json!({ name: past }))));
            assert_eq!(ttl, Some(Duration::from_secs(300)), "{name} {past}");
        }
        // An exp that far back is long expired.
        assert_eq!(
            read(&i, &answer(json!({"exp": past}))),
            Verdict::Inactive,
            "exp {past}"
        );
    }
}

#[test]
fn an_answer_that_is_not_for_this_policy_is_inactive() {
    let i = introspection(json!({}));
    let cases = [
        ("active false", json!({"active": false})),
        ("other issuer", json!({"iss": "https://other.example.test"})),
        ("no issuer", json!({"iss": null})),
        ("other audience", json!({"aud": "billing"})),
        ("no audience", json!({"aud": null})),
        ("audience list without ours", json!({"aud": ["a", "b"]})),
        ("audience of another type", json!({"aud": 7})),
        ("expired", json!({"exp": NOW})),
        ("expired long ago", json!({"exp": NOW - 5000})),
        ("exp not a number", json!({"exp": "tomorrow"})),
        ("nbf in the future", json!({"nbf": NOW + 61})),
        ("iat in the future", json!({"iat": NOW + 61})),
        (
            "a refresh token type",
            json!({"token_type": "refresh_token"}),
        ),
        ("token_type not a string", json!({"token_type": 1})),
    ];
    for (name, extra) in cases {
        assert_eq!(read(&i, &answer(extra)), Verdict::Inactive, "{name}");
    }
}

#[test]
fn required_claims_refuse_a_token_kind_that_the_provider_names_in_a_member_of_its_own() {
    // Keycloak puts the kind of a token in `typ` and Cognito in `token_use`: the
    // operator lists the values an access token carries, and an ID or a refresh
    // token, which the same provider also introspects as active, is not for this policy.
    let keycloak =
        introspection(json!({"required_claims": [{"name": "typ", "one_of": ["Bearer"]}]}));
    assert!(matches!(
        read(&keycloak, &answer(json!({"typ": "Bearer"}))),
        Verdict::Active { .. }
    ));
    for typ in ["ID", "Refresh", "bearer"] {
        assert_eq!(
            read(&keycloak, &answer(json!({"typ": typ}))),
            Verdict::Inactive,
            "{typ}"
        );
    }
    // A member that is absent, or of another type, does not match.
    for extra in [
        json!({}),
        json!({"typ": 1}),
        json!({"typ": ["Bearer", 2]}),
        json!({"typ": {}}),
    ] {
        assert_eq!(read(&keycloak, &answer(extra)), Verdict::Inactive);
    }
    let cognito = introspection(json!({
        "required_claims": [{"name": "token_use", "one_of": ["access"]}]
    }));
    assert!(matches!(
        read(&cognito, &answer(json!({"token_use": "access"}))),
        Verdict::Active { .. }
    ));
    assert_eq!(
        read(&cognito, &answer(json!({"token_use": "id"}))),
        Verdict::Inactive
    );
    // A list of strings matches when it holds one of the values.
    let amr =
        introspection(json!({"required_claims": [{"name": "amr", "one_of": ["pwd", "otp"]}]}));
    assert!(matches!(
        read(&amr, &answer(json!({"amr": ["hwk", "otp"]}))),
        Verdict::Active { .. }
    ));
    assert_eq!(
        read(&amr, &answer(json!({"amr": ["hwk"]}))),
        Verdict::Inactive
    );
    // Every entry has to match.
    let both = introspection(json!({"required_claims": [
        {"name": "typ", "one_of": ["Bearer"]}, {"name": "azp", "one_of": ["orders-web"]}
    ]}));
    assert_eq!(
        read(&both, &answer(json!({"typ": "Bearer", "azp": "other"}))),
        Verdict::Inactive
    );
    assert!(matches!(
        read(
            &both,
            &answer(json!({"typ": "Bearer", "azp": "orders-web"}))
        ),
        Verdict::Active { .. }
    ));
    // Without `required_claims` nothing is asked.
    assert!(matches!(
        read(&introspection(json!({})), &answer(json!({"typ": "ID"}))),
        Verdict::Active { .. }
    ));
}

#[test]
fn skew_of_sixty_seconds_is_allowed_for_nbf_and_iat_and_the_type_is_case_insensitive() {
    let i = introspection(json!({}));
    for extra in [
        json!({"nbf": NOW + 60}),
        json!({"iat": NOW + 60}),
        json!({"token_type": "bearer"}),
        json!({"token_type": "BEARER"}),
        json!({"token_type": null}),
        json!({"aud": ["billing", "orders"]}),
    ] {
        assert!(
            matches!(read(&i, &answer(extra.clone())), Verdict::Active { .. }),
            "{extra}"
        );
    }
}

#[test]
fn a_subject_or_claim_that_cannot_be_read_safely_is_unreadable_and_never_cached() {
    let i = introspection(json!({"identity": {"tenant_claim": "tid"}}));
    for extra in [
        json!({"sub": null}),
        json!({"sub": ""}),
        json!({"sub": 7}),
        json!({"sub": "a\u{7}b"}),
        json!({"sub": "x".repeat(257)}),
        json!({"tid": "Not A Slug"}),
        json!({"scope": 5}),
    ] {
        let verdict = read(&i, &answer(extra.clone()));
        assert_eq!(verdict, Verdict::Unreadable, "{extra}");
        assert!(!i.store(i.hash("t"), &verdict, Instant::now()));
    }
}

#[test]
fn a_body_that_is_not_an_answer_is_an_error_not_an_inactive_token() {
    let i = introspection(json!({}));
    for body in [
        &b"not json"[..],
        b"[]",
        b"7",
        b"\"active\"",
        b"",
        b"{\"sub\":\"a\"}",
        b"{\"active\":\"true\"}",
        b"{\"active\":1}",
        b"{\"active\":null}",
    ] {
        let result = i.read(body, at(NOW));
        assert!(
            matches!(
                result,
                Err(ResponseError::NotJson | ResponseError::NoActiveFlag)
            ),
            "{:?}",
            String::from_utf8_lossy(body)
        );
    }
    assert_eq!(i.read(b"[]", at(NOW)), Err(ResponseError::NotJson));
    assert_eq!(i.read(b"{}", at(NOW)), Err(ResponseError::NoActiveFlag));
}

// ---- the cache ------------------------------------------------------------

#[test]
fn an_active_answer_is_served_until_its_ttl_and_not_after() {
    let i = introspection(json!({"identity": {}}));
    let start = Instant::now();
    let hash = i.hash("token-a");
    assert_eq!(i.lookup(&hash, start), None);
    let verdict = read(&i, &answer(json!({})));
    assert!(i.store(hash, &verdict, start));
    assert!(matches!(
        i.lookup(&hash, start + Duration::from_secs(29)),
        Some(Cached::Active(_))
    ));
    assert_eq!(i.lookup(&hash, start + Duration::from_secs(30)), None);
    assert_eq!(
        i.cache_len(),
        0,
        "an expired entry is dropped when it is read"
    );
}

#[test]
fn an_inactive_answer_is_remembered_for_the_negative_cache_time() {
    let i = introspection(json!({"negative_cache_seconds": 5}));
    let start = Instant::now();
    let hash = i.hash("token-b");
    assert!(i.store(hash, &Verdict::Inactive, start));
    assert_eq!(
        i.lookup(&hash, start + Duration::from_secs(4)),
        Some(Cached::Inactive)
    );
    assert_eq!(i.lookup(&hash, start + Duration::from_secs(5)), None);
    let off = introspection(json!({"negative_cache_seconds": 0}));
    assert!(!off.store(off.hash("t"), &Verdict::Inactive, start));
}

#[test]
fn tokens_have_distinct_hashes_and_the_hash_is_not_the_token() {
    let i = introspection(json!({}));
    assert_eq!(i.hash("a"), i.hash("a"));
    assert_ne!(i.hash("a"), i.hash("b"));
    assert_eq!(
        format!("{:?}", i.hash("secret-token-value")),
        "TokenHash(..)"
    );
}

#[test]
fn a_full_cache_evicts_only_expired_entries_and_never_a_valid_one() {
    let i = introspection(json!({"max_cache_entries": 100, "negative_cache_seconds": 10}));
    let start = Instant::now();
    for n in 0..100 {
        assert!(
            i.store(i.hash(&format!("t{n}")), &Verdict::Inactive, start),
            "{n}"
        );
    }
    assert_eq!(i.cache_len(), 100);
    // Full of valid entries: the next token is not cached and nothing is dropped.
    let late = start + Duration::from_secs(5);
    assert!(!i.store(i.hash("new"), &Verdict::Inactive, late));
    assert_eq!(i.cache_len(), 100);
    assert_eq!(i.lookup(&i.hash("t0"), late), Some(Cached::Inactive));
    // Once the entries have expired, the new token takes the place of the expired ones.
    let later = start + Duration::from_secs(11);
    assert!(i.store(i.hash("new"), &Verdict::Inactive, later));
    assert_eq!(i.cache_len(), 1);
}

#[test]
fn the_hundred_thousand_entry_bound_holds_for_the_largest_setting() {
    let i = introspection(json!({"max_cache_entries": 100_000, "negative_cache_seconds": 60}));
    let settings = i.settings();
    assert_eq!(settings.max_cache_entries, 100_000);
}

// ---- the in-flight bound and the miss limiter -----------------------------

#[test]
fn calls_beyond_max_in_flight_get_no_place_and_a_dropped_permit_returns_its_place() {
    let i = introspection(json!({"max_in_flight": 2}));
    let a = i.acquire().expect("first");
    let b = i.acquire().expect("second");
    assert!(i.acquire().is_none());
    assert_eq!(i.in_flight(), 2);
    drop(a);
    let c = i.acquire().expect("a place was returned");
    assert!(i.acquire().is_none());
    drop((b, c));
    assert_eq!(i.in_flight(), 0);
}

#[test]
fn the_miss_limiter_is_per_client_address_and_refills_over_a_minute() {
    let i = introspection(json!({"miss_limit_per_ip": 3}));
    let start = Instant::now();
    let a: IpAddr = "192.0.2.1".parse().unwrap();
    let b: IpAddr = "192.0.2.2".parse().unwrap();
    for _ in 0..3 {
        assert_eq!(i.charge_miss(Some(a), start), Admission::Allowed);
    }
    assert!(matches!(
        i.charge_miss(Some(a), start),
        Admission::Limited { .. }
    ));
    // Another address has its own bucket, and so does "no address".
    assert_eq!(i.charge_miss(Some(b), start), Admission::Allowed);
    assert_eq!(i.charge_miss(None, start), Admission::Allowed);
    // 3 per minute is one token per 20 seconds.
    assert!(matches!(
        i.charge_miss(Some(a), start + Duration::from_secs(19)),
        Admission::Limited { .. }
    ));
    assert_eq!(
        i.charge_miss(Some(a), start + Duration::from_secs(21)),
        Admission::Allowed
    );
}

#[test]
fn an_ipv6_client_is_one_bucket_per_64_and_a_mapped_ipv4_address_is_its_ipv4_address() {
    let i = introspection(json!({"miss_limit_per_ip": 2}));
    let start = Instant::now();
    let ip = |text: &str| -> Option<IpAddr> { Some(text.parse().unwrap()) };
    // Every address of one /64 spends one budget.
    assert_eq!(
        i.charge_miss(ip("2001:db8:1:2::1"), start),
        Admission::Allowed
    );
    assert_eq!(
        i.charge_miss(ip("2001:db8:1:2:ffff:ffff:ffff:ffff"), start),
        Admission::Allowed
    );
    for address in [
        "2001:db8:1:2::1",
        "2001:db8:1:2:dead:beef:0:1",
        "2001:db8:1:2::",
    ] {
        assert!(
            matches!(i.charge_miss(ip(address), start), Admission::Limited { .. }),
            "{address}"
        );
    }
    // The next /64 has a budget of its own.
    assert_eq!(
        i.charge_miss(ip("2001:db8:1:3::1"), start),
        Admission::Allowed
    );
    // An IPv4-mapped IPv6 address is the IPv4 address.
    assert_eq!(i.charge_miss(ip("192.0.2.5"), start), Admission::Allowed);
    assert_eq!(
        i.charge_miss(ip("::ffff:192.0.2.5"), start),
        Admission::Allowed
    );
    assert!(matches!(
        i.charge_miss(ip("192.0.2.5"), start),
        Admission::Limited { .. }
    ));
}

#[test]
fn a_miss_that_is_given_back_can_be_charged_again() {
    let i = introspection(json!({"miss_limit_per_ip": 1}));
    let start = Instant::now();
    let a: IpAddr = "192.0.2.1".parse().unwrap();
    assert_eq!(i.charge_miss(Some(a), start), Admission::Allowed);
    assert!(matches!(
        i.charge_miss(Some(a), start),
        Admission::Limited { .. }
    ));
    i.refund_miss(Some(a), start);
    assert_eq!(i.charge_miss(Some(a), start), Admission::Allowed);
}

#[test]
fn the_printed_form_carries_settings_only() {
    let i = introspection(json!({"identity": {}}));
    let printed = format!("{i:?}");
    assert!(printed.contains("intro") && !printed.contains("alice"));
}

#[test]
fn the_answers_of_one_policy_stop_at_the_memory_budget_whatever_max_cache_entries_is() {
    // Identities with 64 scopes and 64 roles of 128 bytes take about 19 KiB each (22 KiB with
    // retained claims and a long subject):
    // far fewer of them than `max_cache_entries` fit in the fixed budget.
    let i = introspection(json!({
        "max_cache_entries": 100_000,
        "identity": {"role_claim": ["roles"]}
    }));
    let long = |prefix: &str, n: usize| format!("{prefix}{n:0>width$}", width = 127);
    let scopes: Vec<String> = (0..64).map(|n| long("s", n)).collect();
    let roles: Vec<String> = (0..64).map(|n| long("r", n)).collect();
    let body = answer(json!({"scope": scopes.join(" "), "roles": roles}));
    let verdict = read(&i, &body);
    let (identity, _) = active(verdict.clone());
    let each = identity.retained_bytes();
    assert!(
        (19 * 1024..24 * 1024).contains(&each),
        "64 scopes and 64 roles of 128 bytes are estimated at about 19 KiB, got {each}"
    );
    let start = Instant::now();
    let mut stored = 0usize;
    for n in 0..5_000 {
        if i.store(i.hash(&format!("token-{n}")), &verdict, start) {
            stored += 1;
        }
    }
    assert_eq!(i.cache_len(), stored);
    assert!(
        stored < 5_000,
        "the budget stopped the cache before 5,000 entries"
    );
    assert!(stored * each <= gateway_policy::MAX_CACHE_BYTES);
    assert!(
        (stored + 1) * each > gateway_policy::MAX_CACHE_BYTES,
        "the cache is stopped by the budget, not earlier"
    );
    // Past the budget the token is not cached; the answers already held stay.
    assert_eq!(i.lookup(&i.hash("token-4999"), start), None);
    assert!(i.lookup(&i.hash("token-0"), start).is_some());
}

#[test]
fn typical_identities_are_stopped_by_the_entry_count_long_before_the_budget() {
    let i = introspection(json!({"max_cache_entries": 10_000, "identity": {}}));
    let verdict = read(&i, &answer(json!({})));
    let (identity, _) = active(verdict.clone());
    assert!(identity.retained_bytes() < 1024);
    let start = Instant::now();
    for n in 0..10_000 {
        assert!(i.store(i.hash(&format!("t{n}")), &verdict, start), "{n}");
    }
    assert!(!i.store(i.hash("one-more"), &verdict, start));
    assert_eq!(i.cache_len(), 10_000);
}
