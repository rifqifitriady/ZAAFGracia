mod common;

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use gateway_policy::{JwtError, JwtRules, KeySet, MAX_TOKEN_BYTES, bearer_token, validate};
use openssl::hash::{MessageDigest, hash};
use openssl::pkey::{PKey, Private};
use openssl::sign::Signer;
use serde_json::{Value, json};

const NOW: u64 = 1_800_000_000;

struct Fixture {
    key: PKey<Private>,
    keys: KeySet,
    rules: JwtRules,
}

fn fixture() -> Fixture {
    let key = common::rsa_key(2048);
    let keys = KeySet::parse(&common::jwks(&[common::jwk(&key, "k1")])).unwrap();
    let rules = JwtRules::new(
        "https://issuer.example.test",
        "orders",
        Duration::from_secs(30),
    );
    Fixture { key, keys, rules }
}

fn header() -> Value {
    json!({ "alg": "RS256", "typ": "JWT", "kid": "k1" })
}

fn claims() -> Value {
    json!({
        "iss": "https://issuer.example.test", "aud": "orders", "sub": "user-1",
        "exp": NOW + 300, "iat": NOW - 10
    })
}

fn at(seconds: u64) -> SystemTime {
    UNIX_EPOCH + Duration::from_secs(seconds)
}

fn check(f: &Fixture, token: &str) -> Result<String, JwtError> {
    validate(token, &f.rules, &f.keys, at(NOW)).map(|c| c.subject)
}

#[test]
fn accepts_a_valid_token() {
    let f = fixture();
    assert_eq!(
        check(&f, &common::sign(&header(), &claims(), &f.key)),
        Ok("user-1".into())
    );
}

#[test]
fn accepts_access_token_type_and_audience_lists() {
    let f = fixture();
    let mut h = header();
    h["typ"] = json!("at+jwt");
    let mut c = claims();
    c["aud"] = json!(["billing", "orders"]);
    assert!(check(&f, &common::sign(&h, &c, &f.key)).is_ok());
    // Media types are case-insensitive, the `application/` prefix included.
    for typ in [
        "Application/JWT",
        "APPLICATION/at+jwt",
        "application/at+JWT",
    ] {
        h["typ"] = json!(typ);
        assert!(check(&f, &common::sign(&h, &c, &f.key)).is_ok(), "{typ}");
    }
    h.as_object_mut().unwrap().remove("typ");
    assert!(check(&f, &common::sign(&h, &c, &f.key)).is_ok());
}

fn rfc9068(f: &mut Fixture) {
    f.rules.profile = gateway_config::TokenProfile::Rfc9068;
}

fn access_token_header() -> Value {
    json!({ "alg": "RS256", "typ": "at+jwt", "kid": "k1" })
}

fn access_token_claims() -> Value {
    let mut c = claims();
    c["client_id"] = json!("web");
    c["jti"] = json!("1f0c");
    c
}

#[test]
fn the_generic_profile_is_the_rule_of_v4() {
    let f = fixture();
    assert_eq!(f.rules.profile, gateway_config::TokenProfile::Generic);
    // No typ, JWT and at+jwt are all accepted, with no client_id or jti.
    for typ in [None, Some("JWT"), Some("at+jwt")] {
        let mut h = header();
        match typ {
            Some(t) => h["typ"] = json!(t),
            None => {
                h.as_object_mut().unwrap().remove("typ");
            }
        }
        assert!(
            check(&f, &common::sign(&h, &claims(), &f.key)).is_ok(),
            "{typ:?}"
        );
    }
}

#[test]
fn the_rfc9068_profile_needs_typ_at_jwt_and_client_id_and_jti() {
    let mut f = fixture();
    rfc9068(&mut f);
    let ok = common::sign(&access_token_header(), &access_token_claims(), &f.key);
    assert_eq!(check(&f, &ok), Ok("user-1".into()));
    // The media-type spellings of the generic rule still apply to `at+jwt`.
    for typ in ["AT+JWT", "application/at+jwt"] {
        let mut h = access_token_header();
        h["typ"] = json!(typ);
        assert!(
            check(&f, &common::sign(&h, &access_token_claims(), &f.key)).is_ok(),
            "{typ}"
        );
    }
    // typ JWT, another type, or none: an ID token or a generic JWT, not an access token.
    for typ in [Some("JWT"), Some("id_token"), Some("at+jwt+x"), None] {
        let mut h = access_token_header();
        match typ {
            Some(t) => h["typ"] = json!(t),
            None => {
                h.as_object_mut().unwrap().remove("typ");
            }
        }
        assert_eq!(
            check(&f, &common::sign(&h, &access_token_claims(), &f.key)),
            Err(JwtError::UnsupportedType),
            "{typ:?}"
        );
    }
    for missing in ["client_id", "jti"] {
        let mut c = access_token_claims();
        c.as_object_mut().unwrap().remove(missing);
        assert_eq!(
            check(&f, &common::sign(&access_token_header(), &c, &f.key)),
            Err(JwtError::ProfileClaimMissing),
            "{missing}"
        );
    }
    for wrong in [json!(7), json!(""), json!(["a"]), json!(null)] {
        let mut c = access_token_claims();
        c["jti"] = wrong.clone();
        assert_eq!(
            check(&f, &common::sign(&access_token_header(), &c, &f.key)),
            Err(JwtError::ProfileClaimMissing),
            "{wrong}"
        );
    }
}

fn require(f: &mut Fixture, name: &str, one_of: &[&str]) {
    f.rules.required_claims.push(gateway_config::ClaimMatch {
        name: name.into(),
        one_of: one_of.iter().map(|s| s.to_string()).collect(),
    });
}

#[test]
fn a_required_claim_must_equal_or_contain_one_of_the_values() {
    let mut f = fixture();
    require(&mut f, "token_use", &["access", "at"]);
    let sign = |c: &Value| common::sign(&header(), c, &f.key);
    for ok in [json!("access"), json!("at"), json!(["id", "access"])] {
        let mut c = claims();
        c["token_use"] = ok.clone();
        assert!(check(&f, &sign(&c)).is_ok(), "{ok}");
    }
    // ID and refresh tokens of the same issuer, signed with the same keys, are refused.
    for bad in [
        json!("id"),
        json!("refresh"),
        json!("ACCESS"),
        json!(["id", "refresh"]),
        json!([]),
        json!(7),
        json!(true),
        json!({"v": "access"}),
        json!(["access", 7]),
        json!(null),
    ] {
        let mut c = claims();
        c["token_use"] = bad.clone();
        assert_eq!(
            check(&f, &sign(&c)),
            Err(JwtError::RequiredClaimMismatch),
            "{bad}"
        );
    }
    assert_eq!(
        check(&f, &sign(&claims())),
        Err(JwtError::RequiredClaimMismatch),
        "absent"
    );
}

#[test]
fn every_required_claim_must_match() {
    let mut f = fixture();
    require(&mut f, "token_use", &["access"]);
    require(&mut f, "azp", &["web", "mobile"]);
    let mut c = claims();
    c["token_use"] = json!("access");
    c["azp"] = json!("mobile");
    assert!(check(&f, &common::sign(&header(), &c, &f.key)).is_ok());
    c["azp"] = json!("batch");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::RequiredClaimMismatch)
    );
}

#[test]
fn rejects_alg_none() {
    let f = fixture();
    let h = json!({ "alg": "none", "kid": "k1" });
    let token = format!(
        "{}.{}.",
        common::b64(&serde_json::to_vec(&h).unwrap()),
        common::b64(&serde_json::to_vec(&claims()).unwrap())
    );
    assert_eq!(check(&f, &token), Err(JwtError::UnsupportedAlgorithm));
    let with_sig = format!("{token}AAAA");
    assert_eq!(check(&f, &with_sig), Err(JwtError::UnsupportedAlgorithm));
}

#[test]
fn rejects_hs256_signed_with_the_public_key() {
    // Key confusion: HMAC keyed with the RSA public key's PEM.
    let f = fixture();
    let h = json!({ "alg": "HS256", "kid": "k1" });
    let input = format!(
        "{}.{}",
        common::b64(&serde_json::to_vec(&h).unwrap()),
        common::b64(&serde_json::to_vec(&claims()).unwrap())
    );
    let secret = PKey::hmac(&f.key.public_key_to_pem().unwrap()).unwrap();
    let mut signer = Signer::new(MessageDigest::sha256(), &secret).unwrap();
    signer.update(input.as_bytes()).unwrap();
    let token = format!("{input}.{}", common::b64(&signer.sign_to_vec().unwrap()));
    assert_eq!(check(&f, &token), Err(JwtError::UnsupportedAlgorithm));
}

#[test]
fn rejects_a_forged_signature() {
    let f = fixture();
    let attacker = common::rsa_key(2048);
    assert_eq!(
        check(&f, &common::sign(&header(), &claims(), &attacker)),
        Err(JwtError::BadSignature)
    );
    // Claims changed after signing.
    let token = common::sign(&header(), &claims(), &f.key);
    let mut parts: Vec<String> = token.split('.').map(str::to_string).collect();
    let mut c = claims();
    c["sub"] = json!("admin");
    parts[1] = common::b64(&serde_json::to_vec(&c).unwrap());
    assert_eq!(check(&f, &parts.join(".")), Err(JwtError::BadSignature));
}

#[test]
fn rejects_forgery_with_exponent_one() {
    // With e = 1, s^e mod n == s: the "signature" is the PKCS#1 v1.5
    // encoding of the digest, which anyone can build without a private key.
    let f = fixture();
    let n = f.key.rsa().unwrap().n().to_vec();
    let mut weak = common::jwk(&f.key, "weak");
    weak["e"] = json!(common::b64(&[1]));
    let keys = KeySet::parse(&common::jwks(&[common::jwk(&f.key, "k1"), weak])).unwrap();
    let h = json!({ "alg": "RS256", "kid": "weak" });
    let mut c = claims();
    c["sub"] = json!("admin");
    let input = format!(
        "{}.{}",
        common::b64(&serde_json::to_vec(&h).unwrap()),
        common::b64(&serde_json::to_vec(&c).unwrap())
    );
    let digest = hash(MessageDigest::sha256(), input.as_bytes()).unwrap();
    let digest_info: [u8; 19] = [
        0x30, 0x31, 0x30, 0x0d, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01,
        0x05, 0x00, 0x04, 0x20,
    ];
    let mut em = vec![0x00, 0x01];
    em.resize(n.len() - 1 - digest_info.len() - digest.len(), 0xff);
    em.push(0x00);
    em.extend_from_slice(&digest_info);
    em.extend_from_slice(&digest);
    let token = format!("{input}.{}", common::b64(&em));
    assert_eq!(
        validate(&token, &f.rules, &keys, at(NOW)),
        Err(JwtError::UnknownKeyId)
    );
}

#[test]
fn rejects_unknown_or_missing_kid() {
    let f = fixture();
    let mut h = header();
    h["kid"] = json!("k2");
    assert_eq!(
        check(&f, &common::sign(&h, &claims(), &f.key)),
        Err(JwtError::UnknownKeyId)
    );
    h.as_object_mut().unwrap().remove("kid");
    assert_eq!(
        check(&f, &common::sign(&h, &claims(), &f.key)),
        Err(JwtError::MissingKeyId)
    );
}

#[test]
fn rejects_other_token_types_and_crit() {
    let f = fixture();
    for typ in ["refresh+jwt", "JOSE", "id_token"] {
        let mut h = header();
        h["typ"] = json!(typ);
        assert_eq!(
            check(&f, &common::sign(&h, &claims(), &f.key)),
            Err(JwtError::UnsupportedType),
            "{typ}"
        );
    }
    let mut h = header();
    h["crit"] = json!(["exp"]);
    assert_eq!(
        check(&f, &common::sign(&h, &claims(), &f.key)),
        Err(JwtError::CriticalHeader)
    );
}

#[test]
fn issuer_and_audience_come_from_the_policy() {
    let f = fixture();
    let mut c = claims();
    c["iss"] = json!("https://evil.example.test");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongIssuer)
    );
    let mut c = claims();
    c["aud"] = json!("billing");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongAudience)
    );
    let mut c = claims();
    c.as_object_mut().unwrap().remove("aud");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongAudience)
    );
    let mut c = claims();
    c["aud"] = json!([]);
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongAudience)
    );
    let mut c = claims();
    c["iss"] = json!("https://issuer.example.test/");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongIssuer)
    );
}

#[test]
fn expiry_boundary_honours_clock_skew() {
    let f = fixture();
    let mut c = claims();
    c["exp"] = json!(NOW - 30);
    let token = common::sign(&header(), &c, &f.key);
    assert_eq!(
        validate(&token, &f.rules, &f.keys, at(NOW)),
        Err(JwtError::Expired)
    );
    assert!(validate(&token, &f.rules, &f.keys, at(NOW - 1)).is_ok());
    c.as_object_mut().unwrap().remove("exp");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::MissingExpiry)
    );
}

#[test]
fn not_before_and_issued_at_honour_clock_skew() {
    let f = fixture();
    let mut c = claims();
    c["nbf"] = json!(NOW + 30);
    let token = common::sign(&header(), &c, &f.key);
    assert!(validate(&token, &f.rules, &f.keys, at(NOW)).is_ok());
    assert_eq!(
        validate(&token, &f.rules, &f.keys, at(NOW - 1)),
        Err(JwtError::NotYetValid)
    );
    let mut c = claims();
    c["iat"] = json!(NOW + 31);
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::IssuedInFuture)
    );
    let mut c = claims();
    c["exp"] = json!("tomorrow");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::Malformed)
    );
}

#[test]
fn numeric_dates_may_be_fractional_but_must_be_finite() {
    let f = fixture();
    let mut c = claims();
    c["exp"] = json!(NOW as f64 + 0.5);
    assert!(check(&f, &common::sign(&header(), &c, &f.key)).is_ok());
    // 1e400 overflows f64: the payload is not valid JSON for the parser.
    let raw = br#"{"iss":"https://issuer.example.test","aud":"orders","sub":"u","exp":1e400}"#;
    let input = format!(
        "{}.{}",
        common::b64(&serde_json::to_vec(&header()).unwrap()),
        common::b64(raw)
    );
    let mut signer = Signer::new(MessageDigest::sha256(), &f.key).unwrap();
    signer.update(input.as_bytes()).unwrap();
    let token = format!("{input}.{}", common::b64(&signer.sign_to_vec().unwrap()));
    assert_eq!(check(&f, &token), Err(JwtError::Malformed));
}

#[test]
fn requires_a_subject() {
    let f = fixture();
    let mut c = claims();
    c.as_object_mut().unwrap().remove("sub");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::MissingSubject)
    );
    c["sub"] = json!("");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::MissingSubject)
    );
    // Later steps may put the subject in headers or logs.
    for sub in ["user\r\nx-admin: 1", "a\u{0}b", "tab\there", "del\u{7f}"] {
        c["sub"] = json!(sub);
        assert_eq!(
            check(&f, &common::sign(&header(), &c, &f.key)),
            Err(JwtError::MissingSubject),
            "{sub:?}"
        );
    }
    c["sub"] = json!("user@example.test ünïcode");
    assert!(check(&f, &common::sign(&header(), &c, &f.key)).is_ok());
}

#[test]
fn rejects_malformed_tokens() {
    let f = fixture();
    let good = common::sign(&header(), &claims(), &f.key);
    for (bad, expected) in [
        ("".to_string(), JwtError::Malformed),
        ("a.b".to_string(), JwtError::Malformed),
        (format!("{good}.extra"), JwtError::Malformed),
        (good.replacen('.', "=.", 1), JwtError::Malformed),
        ("!!!.e30.AAAA".to_string(), JwtError::Malformed),
        // `e30` is `{}`: a header without `alg`.
        ("e30.e30.AAAA".to_string(), JwtError::UnsupportedAlgorithm),
        ("a".repeat(MAX_TOKEN_BYTES + 1), JwtError::Malformed),
    ] {
        assert_eq!(check(&f, &bad), Err(expected), "{bad}");
    }
}

#[test]
fn bearer_token_needs_exactly_one_bearer_header() {
    assert_eq!(bearer_token(&["Bearer abc.def.ghi"]), Some("abc.def.ghi"));
    assert_eq!(bearer_token(&["bearer  abc"]), Some("abc"));
    assert_eq!(bearer_token(&[]), None);
    assert_eq!(bearer_token(&["Bearer a", "Bearer b"]), None);
    assert_eq!(bearer_token(&["Basic dXNlcg=="]), None);
    assert_eq!(bearer_token(&["Bearer"]), None);
    assert_eq!(bearer_token(&["Bearer "]), None);
    assert_eq!(bearer_token(&["Bearer a b"]), None);
    let long = format!("Bearer {}", "a".repeat(MAX_TOKEN_BYTES + 1));
    assert_eq!(bearer_token(&[long.as_str()]), None);
}
