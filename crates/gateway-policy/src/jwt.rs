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

use crate::jwks::KeySet;

/// Longest token accepted, in bytes.
pub const MAX_TOKEN_BYTES: usize = 8192;
const MAX_SUBJECT_BYTES: usize = 256;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JwtRules {
    pub issuer: String,
    pub audience: String,
    pub clock_skew: Duration,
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
    if let Some(typ) = header.get("typ") {
        let typ = typ.as_str().ok_or(JwtError::UnsupportedType)?;
        // Media types are case-insensitive (RFC 7515 section 4.1.9).
        const PREFIX: &str = "application/";
        let typ = match typ.get(..PREFIX.len()) {
            Some(prefix) if prefix.eq_ignore_ascii_case(PREFIX) => &typ[PREFIX.len()..],
            _ => typ,
        };
        if !(typ.eq_ignore_ascii_case("jwt") || typ.eq_ignore_ascii_case("at+jwt")) {
            return Err(JwtError::UnsupportedType);
        }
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
