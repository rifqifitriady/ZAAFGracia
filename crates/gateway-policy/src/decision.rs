//! The outcome of a route's native policies.

/// Why a request was refused before it reached an upstream.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Rejection {
    /// No usable `Authorization: Bearer` credential.
    MissingToken,
    /// A Bearer token that failed validation.
    InvalidToken,
    /// The JWKS has never been fetched, or is older than `max_stale_seconds`.
    KeysUnavailable,
    /// The route's rate-limit bucket for this key is empty.
    RateLimited { retry_after_secs: u64 },
}

impl Rejection {
    pub fn status(self) -> u16 {
        match self {
            Rejection::MissingToken | Rejection::InvalidToken => 401,
            Rejection::KeysUnavailable => 503,
            Rejection::RateLimited { .. } => 429,
        }
    }

    /// Stable error code for the response body and the access log.
    pub fn code(self) -> &'static str {
        match self {
            Rejection::MissingToken | Rejection::InvalidToken => "unauthorized",
            Rejection::KeysUnavailable => "jwks_unavailable",
            Rejection::RateLimited { .. } => "rate_limited",
        }
    }

    /// Extra response headers (RFC 6750 `WWW-Authenticate`, RFC 9110
    /// `Retry-After`). Values never echo request data.
    pub fn headers(self) -> Vec<(&'static str, String)> {
        match self {
            Rejection::MissingToken => vec![("www-authenticate", "Bearer".into())],
            Rejection::InvalidToken => {
                vec![("www-authenticate", "Bearer error=\"invalid_token\"".into())]
            }
            Rejection::KeysUnavailable => vec![],
            Rejection::RateLimited { retry_after_secs } => {
                vec![("retry-after", retry_after_secs.to_string())]
            }
        }
    }
}

/// The validated caller of a request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Identity {
    /// The JWT policy that validated the token.
    pub policy_id: String,
    pub subject: String,
}
