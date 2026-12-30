//! The outcome of a route's native policies.

use crate::client_cert::ClientCertReason;
use crate::registry::KeyFailure;

/// Why a presented API key was refused. Closed; the client sees one 401 for
/// all of them and only the access log tells them apart.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyReason {
    /// The header does not hold exactly one well-formed key.
    Malformed,
    Unknown,
    Expired,
    Revoked,
    Resurrected,
}

impl KeyReason {
    pub fn as_str(self) -> &'static str {
        match self {
            KeyReason::Malformed => "malformed",
            KeyReason::Unknown => "unknown",
            KeyReason::Expired => "expired",
            KeyReason::Revoked => "revoked",
            KeyReason::Resurrected => "resurrected",
        }
    }
}

impl From<KeyFailure> for KeyReason {
    fn from(failure: KeyFailure) -> Self {
        match failure {
            KeyFailure::Unknown => KeyReason::Unknown,
            KeyFailure::Expired => KeyReason::Expired,
            KeyFailure::Revoked => KeyReason::Revoked,
            KeyFailure::Resurrected => KeyReason::Resurrected,
        }
    }
}

/// Why a request was refused before it reached an upstream.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Rejection {
    /// No credential of any bound authenticator was presented (for a JWT
    /// policy: no usable `Authorization: Bearer` header).
    MissingToken,
    /// A Bearer token that failed validation.
    InvalidToken,
    /// A token that passed validation (signature, issuer, audience, times)
    /// but whose identity claims cannot be read safely: a claim of the wrong
    /// shape, a value over the bounds, a tenant that is not a slug. The client
    /// sees the same 401 as for `InvalidToken`; the access log and the metric
    /// say `identity`, so an operator can tell a bad claim from a forged token.
    InvalidIdentity,
    /// An API key that failed verification.
    InvalidKey(KeyReason),
    /// The JWKS has never been fetched, or is older than `max_stale_seconds`.
    KeysUnavailable,
    /// No set of the API key set was received yet.
    CredentialsUnavailable,
    /// The node's set is older than the posture allows.
    CredentialsStale,
    /// The caller is authenticated but an `authorization` policy refuses it.
    Forbidden,
    /// The route's rate-limit bucket for this key is empty.
    RateLimited { retry_after_secs: u64 },
    /// The connection's client certificate did not authenticate the request.
    /// The client sees one 401 whatever the reason; the log and the metric
    /// carry it.
    ClientCert(ClientCertReason),
    /// An `introspection` policy: the bearer token is empty of meaning before
    /// any call is made (longer than 4096 bytes, or not the `b64token` grammar
    /// of RFC 6750), or it was presented in a form that is not one clean
    /// `Bearer` line. The client sees the same 401 as for `InvalidToken`; the
    /// access log says `malformed`.
    MalformedToken,
    /// The introspection endpoint answered `active: false`, or an answer that
    /// does not name this policy's issuer and audience. Same 401; the log says
    /// `inactive`.
    InactiveToken,
    /// The endpoint cannot be asked or did not answer correctly (transport
    /// failure, deadline, redirect, status other than 200, a body that is not
    /// JSON or is too large), or the gateway has no capacity to ask. The
    /// request is refused (fail closed); a cached answer is the only
    /// exception and is never a rejection.
    IntrospectionUnavailable,
    /// The client's miss bucket of an `introspection` policy is empty: the
    /// leader of a call would have been made and the budget of this client
    /// address is spent. 429 `rate_limited` like a route limit, but a
    /// rejection of its own so that the access log and the metrics tell the
    /// two apart (`auth_reason` `limited`).
    IntrospectionLimited { retry_after_secs: u64 },
}

impl Rejection {
    pub fn status(self) -> u16 {
        match self {
            Rejection::MissingToken
            | Rejection::InvalidToken
            | Rejection::InvalidIdentity
            | Rejection::InvalidKey(_)
            | Rejection::ClientCert(_)
            | Rejection::MalformedToken
            | Rejection::InactiveToken => 401,
            Rejection::Forbidden => 403,
            Rejection::KeysUnavailable
            | Rejection::CredentialsUnavailable
            | Rejection::CredentialsStale
            | Rejection::IntrospectionUnavailable => 503,
            Rejection::RateLimited { .. } | Rejection::IntrospectionLimited { .. } => 429,
        }
    }

    /// Stable error code for the response body and the access log.
    pub fn code(self) -> &'static str {
        match self {
            Rejection::MissingToken
            | Rejection::InvalidToken
            | Rejection::InvalidIdentity
            | Rejection::InvalidKey(_)
            | Rejection::ClientCert(_)
            | Rejection::MalformedToken
            | Rejection::InactiveToken => "unauthorized",
            Rejection::Forbidden => "forbidden",
            Rejection::KeysUnavailable => "jwks_unavailable",
            Rejection::CredentialsUnavailable => "credentials_unavailable",
            Rejection::CredentialsStale => "credentials_stale",
            Rejection::IntrospectionUnavailable => "introspection_unavailable",
            Rejection::RateLimited { .. } | Rejection::IntrospectionLimited { .. } => {
                "rate_limited"
            }
        }
    }

    /// The closed `auth_reason` of the access log for a refusal of the
    /// authentication step; `None` for the other refusals.
    pub fn auth_reason(self) -> Option<&'static str> {
        match self {
            Rejection::MissingToken => Some("missing"),
            Rejection::InvalidToken => Some("invalid"),
            Rejection::InvalidIdentity => Some("identity"),
            Rejection::InvalidKey(reason) => Some(reason.as_str()),
            Rejection::CredentialsUnavailable | Rejection::IntrospectionUnavailable => {
                Some("unavailable")
            }
            Rejection::CredentialsStale => Some("stale_set"),
            Rejection::ClientCert(reason) => Some(reason.as_str()),
            Rejection::MalformedToken => Some("malformed"),
            Rejection::InactiveToken => Some("inactive"),
            Rejection::IntrospectionLimited { .. } => Some("limited"),
            Rejection::KeysUnavailable | Rejection::Forbidden | Rejection::RateLimited { .. } => {
                None
            }
        }
    }

    /// Extra response headers (RFC 6750 `WWW-Authenticate`, RFC 9110
    /// `Retry-After`) for a route that binds a JWT policy only. A route that
    /// binds an API key policy asks `PolicySet::response_headers`, which
    /// names the key header. Values never echo request data.
    pub fn headers(self) -> Vec<(&'static str, String)> {
        match self {
            Rejection::MissingToken => vec![("www-authenticate", "Bearer".into())],
            Rejection::InvalidToken
            | Rejection::InvalidIdentity
            | Rejection::MalformedToken
            | Rejection::InactiveToken => {
                vec![("www-authenticate", "Bearer error=\"invalid_token\"".into())]
            }
            // A certificate is not offered in a challenge: there is no scheme
            // for the client to retry with.
            Rejection::InvalidKey(_)
            | Rejection::KeysUnavailable
            | Rejection::CredentialsUnavailable
            | Rejection::CredentialsStale
            | Rejection::Forbidden
            | Rejection::ClientCert(_)
            | Rejection::IntrospectionUnavailable => vec![],
            Rejection::RateLimited { retry_after_secs }
            | Rejection::IntrospectionLimited { retry_after_secs } => {
                vec![("retry-after", retry_after_secs.to_string())]
            }
        }
    }
}
