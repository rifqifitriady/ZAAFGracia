//! The outcome of a route's native policies.

/// Why a request was refused before it reached an upstream.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Rejection {
    /// No usable `Authorization: Bearer` credential.
    MissingToken,
    /// A Bearer token that failed validation.
    InvalidToken,
    /// A token that passed validation (signature, issuer, audience, times)
    /// but whose identity claims cannot be read safely: a claim of the wrong
    /// shape, a value over the bounds, a tenant that is not a slug. The client
    /// sees the same 401 as for `InvalidToken`; the access log and the metric
    /// say `identity`, so an operator can tell a bad claim from a forged token.
    InvalidIdentity,
    /// The JWKS has never been fetched, or is older than `max_stale_seconds`.
    KeysUnavailable,
    /// The caller is authenticated but an `authorization` policy refuses it.
    Forbidden,
    /// The route's rate-limit bucket for this key is empty.
    RateLimited { retry_after_secs: u64 },
}

impl Rejection {
    pub fn status(self) -> u16 {
        match self {
            Rejection::MissingToken | Rejection::InvalidToken | Rejection::InvalidIdentity => 401,
            Rejection::Forbidden => 403,
            Rejection::KeysUnavailable => 503,
            Rejection::RateLimited { .. } => 429,
        }
    }

    /// Stable error code for the response body and the access log.
    pub fn code(self) -> &'static str {
        match self {
            Rejection::MissingToken | Rejection::InvalidToken | Rejection::InvalidIdentity => {
                "unauthorized"
            }
            Rejection::Forbidden => "forbidden",
            Rejection::KeysUnavailable => "jwks_unavailable",
            Rejection::RateLimited { .. } => "rate_limited",
        }
    }

    /// Extra response headers (RFC 6750 `WWW-Authenticate`, RFC 9110
    /// `Retry-After`). Values never echo request data.
    pub fn headers(self) -> Vec<(&'static str, String)> {
        match self {
            Rejection::MissingToken => vec![("www-authenticate", "Bearer".into())],
            Rejection::InvalidToken | Rejection::InvalidIdentity => {
                vec![("www-authenticate", "Bearer error=\"invalid_token\"".into())]
            }
            Rejection::KeysUnavailable | Rejection::Forbidden => vec![],
            Rejection::RateLimited { retry_after_secs } => {
                vec![("retry-after", retry_after_secs.to_string())]
            }
        }
    }
}
