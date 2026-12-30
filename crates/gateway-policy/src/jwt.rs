//! RS256 JWT access-token validation (RFC 7519, RFC 8725).
//!
//! The signature is verified by OpenSSL (RSASSA-PKCS1-v1_5 with SHA-256)
//! before any claim is read. Only `alg: RS256` is accepted, the key comes from
//! the configured JWKS by `kid`, and the issuer and audience come from the
//! policy, never from the token. Errors carry no token or claim values.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use openssl::hash::MessageDigest;
use openssl::sign::Verifier;
use serde_json::{Map, Value};

use gateway_config::{ClaimMatch, TokenProfile};

use crate::jwks::KeySet;

/// Longest token accepted, in bytes.
pub const MAX_TOKEN_BYTES: usize = 8192;
const MAX_SUBJECT_BYTES: usize = 256;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JwtRules {
    pub issuer: String,
    pub audience: String,
    pub clock_skew: Duration,
    /// `generic` is the original rule; `rfc9068` is the access-token profile.
    pub profile: TokenProfile,
    /// Top-level claims that must hold one of the listed values. Empty:
    /// nothing extra is required.
    pub required_claims: Vec<ClaimMatch>,
}

impl JwtRules {
    /// The original rules: the generic profile and no required claim.
    pub fn new(
        issuer: impl Into<String>,
        audience: impl Into<String>,
        clock_skew: Duration,
    ) -> Self {
        Self {
            issuer: issuer.into(),
            audience: audience.into(),
            clock_skew,
            profile: TokenProfile::Generic,
            required_claims: Vec::new(),
        }
    }
}

/// Why a token was refused. Every variant means 401 to the client.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JwtError {
    Malformed,
    UnsupportedAlgorithm,
    UnsupportedType,
    CriticalHeader,
    MissingKeyId,
    UnknownKeyId,
    BadSignature,
    WrongIssuer,
    WrongAudience,
    MissingExpiry,
    Expired,
    NotYetValid,
    IssuedInFuture,
    MissingSubject,
    /// `rfc9068`: `client_id` or `jti` is missing or not a non-empty string.
    ProfileClaimMissing,
    /// `required_claims`: a claim is absent, of another type, or holds none of the values.
    RequiredClaimMismatch,
}

/// The claims a later step may use.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Claims {
    pub subject: String,
}

/// A token that passed every check of `validate`, with the whole claim set
/// the signature covers, for the identity extraction.
#[derive(Clone, PartialEq)]
pub struct Verified {
    pub subject: String,
    pub claims: Map<String, Value>,
}

/// The claims are the caller's data: the printed form carries sizes only.
impl std::fmt::Debug for Verified {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Verified")
            .field("subject_bytes", &self.subject.len())
            .field("claims", &self.claims.len())
            .finish_non_exhaustive()
    }
}

/// Returns the token of an `Authorization: Bearer <token>` header. `values`
/// are every `Authorization` header value; anything other than exactly one
/// well-formed Bearer credential is refused.
pub fn bearer_token<'a>(values: &[&'a str]) -> Option<&'a str> {
    let [value] = values else { return None };
    let (scheme, token) = value.split_once(' ')?;
    if !scheme.eq_ignore_ascii_case("bearer") {
        return None;
    }
    let token = token.trim_start_matches(' ');
    let b64token = |b: u8| b.is_ascii_alphanumeric() || b"-._~+/=".contains(&b);
    (!token.is_empty() && token.len() <= MAX_TOKEN_BYTES && token.bytes().all(b64token))
        .then_some(token)
}

pub fn validate(
    token: &str,
    rules: &JwtRules,
    keys: &KeySet,
    now: SystemTime,
) -> Result<Claims, JwtError> {
    validate_verified(token, rules, keys, now).map(|v| Claims { subject: v.subject })
}

/// `validate`, keeping the claims. Every claim here was read after the
/// signature check.
pub fn validate_verified(
    token: &str,
    rules: &JwtRules,
    keys: &KeySet,
    now: SystemTime,
) -> Result<Verified, JwtError> {
    if token.len() > MAX_TOKEN_BYTES {
        return Err(JwtError::Malformed);
    }
    let mut parts = token.split('.');
    let (Some(header_b64), Some(payload_b64), Some(signature_b64), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(JwtError::Malformed);
    };
    let header = json_object(header_b64)?;
    if header.get("alg").and_then(Value::as_str) != Some("RS256") {
        return Err(JwtError::UnsupportedAlgorithm);
    }
    if header.contains_key("crit") {
        return Err(JwtError::CriticalHeader);
    }
    match header.get("typ") {
        Some(typ) => {
            let typ = typ.as_str().ok_or(JwtError::UnsupportedType)?;
            // Media types are case-insensitive (RFC 7515 section 4.1.9).
            const PREFIX: &str = "application/";
            let typ = match typ.get(..PREFIX.len()) {
                Some(prefix) if prefix.eq_ignore_ascii_case(PREFIX) => &typ[PREFIX.len()..],
                _ => typ,
            };
            let access_token = typ.eq_ignore_ascii_case("at+jwt");
            let generic = typ.eq_ignore_ascii_case("jwt") || access_token;
            // The profile of RFC 9068 section 2.1: only `at+jwt` is an access token.
            let accepted = match rules.profile {
                TokenProfile::Generic => generic,
                TokenProfile::Rfc9068 => access_token,
            };
            if !accepted {
                return Err(JwtError::UnsupportedType);
            }
        }
        // RFC 9068 section 4: the type is required, so a token without one is an ID or refresh
        // token (or a generic JWT), never an access token.
        None if rules.profile == TokenProfile::Rfc9068 => return Err(JwtError::UnsupportedType),
        None => {}
    }
    let kid = header
        .get("kid")
        .and_then(Value::as_str)
        .ok_or(JwtError::MissingKeyId)?;
    let key = keys.get(kid).ok_or(JwtError::UnknownKeyId)?;

    let signature = URL_SAFE_NO_PAD
        .decode(signature_b64)
        .map_err(|_| JwtError::Malformed)?;
    let signing_input = &token[..header_b64.len() + 1 + payload_b64.len()];
    let verified = Verifier::new(MessageDigest::sha256(), key)
        .and_then(|mut v| {
            v.update(signing_input.as_bytes())?;
            v.verify(&signature)
        })
        .unwrap_or(false);
    if !verified {
        return Err(JwtError::BadSignature);
    }

    let claims = json_object(payload_b64)?;
    if claims.get("iss").and_then(Value::as_str) != Some(rules.issuer.as_str()) {
        return Err(JwtError::WrongIssuer);
    }
    let audience_ok = match claims.get("aud") {
        Some(Value::String(aud)) => aud == &rules.audience,
        Some(Value::Array(auds)) => auds.iter().any(|a| a.as_str() == Some(&rules.audience)),
        _ => false,
    };
    if !audience_ok {
        return Err(JwtError::WrongAudience);
    }
    if rules.profile == TokenProfile::Rfc9068 {
        for name in ["client_id", "jti"] {
            if !claims
                .get(name)
                .and_then(Value::as_str)
                .is_some_and(|v| !v.is_empty())
            {
                return Err(JwtError::ProfileClaimMissing);
            }
        }
    }
    for required in &rules.required_claims {
        if !claim_has_one_of(&claims, required) {
            return Err(JwtError::RequiredClaimMismatch);
        }
    }
    let now = now
        .duration_since(UNIX_EPOCH)
        .map_err(|_| JwtError::Expired)?
        .as_secs_f64();
    let skew = rules.clock_skew.as_secs_f64();
    let exp = numeric_date(&claims, "exp")?.ok_or(JwtError::MissingExpiry)?;
    if now >= exp + skew {
        return Err(JwtError::Expired);
    }
    if numeric_date(&claims, "nbf")?.is_some_and(|nbf| now + skew < nbf) {
        return Err(JwtError::NotYetValid);
    }
    if numeric_date(&claims, "iat")?.is_some_and(|iat| iat > now + skew) {
        return Err(JwtError::IssuedInFuture);
    }
    // Later steps may carry the subject into headers or log lines, so control
    // characters (CR, LF, NUL, tab, DEL and the C1 range) are refused.
    let subject = claims
        .get("sub")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.len() <= MAX_SUBJECT_BYTES)
        .filter(|s| !s.chars().any(char::is_control))
        .ok_or(JwtError::MissingSubject)?
        .to_string();
    Ok(Verified { subject, claims })
}

/// Whether the top-level claim `required.name` is a string equal to one of
/// `required.one_of`, or an array of strings that holds one. Any other shape
/// (a number, an object, an array with a non-string) is not a match.
pub(crate) fn claim_has_one_of(claims: &Map<String, Value>, required: &ClaimMatch) -> bool {
    let wanted = |value: &str| required.one_of.iter().any(|v| v == value);
    match claims.get(&required.name) {
        Some(Value::String(value)) => wanted(value),
        Some(Value::Array(values)) => {
            values.iter().all(Value::is_string)
                && values.iter().filter_map(Value::as_str).any(wanted)
        }
        _ => false,
    }
}

/// A base64url JSON object. A member name that appears twice resolves to
/// its last value (RFC 7515 section 4 permits this); the signature covers
/// the exact bytes, so only the issuer can produce such a token. Rejecting
/// duplicates would need a direct `serde` dependency for a custom visitor.
fn json_object(segment: &str) -> Result<Map<String, Value>, JwtError> {
    let bytes = URL_SAFE_NO_PAD
        .decode(segment)
        .map_err(|_| JwtError::Malformed)?;
    match serde_json::from_slice(&bytes) {
        Ok(Value::Object(map)) => Ok(map),
        _ => Err(JwtError::Malformed),
    }
}

/// A NumericDate claim: absent is `None`; present but not a finite number
/// is malformed.
fn numeric_date(claims: &Map<String, Value>, name: &str) -> Result<Option<f64>, JwtError> {
    match claims.get(name) {
        None => Ok(None),
        Some(value) => value
            .as_f64()
            .filter(|v| v.is_finite())
            .map(Some)
            .ok_or(JwtError::Malformed),
    }
}
