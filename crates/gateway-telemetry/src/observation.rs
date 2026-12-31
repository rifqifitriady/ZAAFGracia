use std::net::{IpAddr, SocketAddr};
use std::time::Duration;

/// Everything recorded about one finished request. Built once in the proxy's
/// `logging` phase; metrics and the access log both read it.
#[derive(Debug, Clone, Default)]
pub struct Observation<'a> {
    pub request_id: &'a str,
    pub generation: u64,
    pub listener_id: &'a str,
    /// `http/1.0`, `http/1.1` or `h2`.
    pub protocol: &'static str,
    pub tls: bool,
    /// The resolved client (E1a): the TCP peer, or the client a trusted
    /// proxy reported when the listener configures `client_ip`. Canonical
    /// (IPv4-mapped addresses written as IPv4).
    pub client_ip: Option<IpAddr>,
    /// The TCP peer, canonical; `None` for non-IP sockets.
    pub peer_ip: Option<IpAddr>,
    /// Why the forwarded chain was not used (`malformed`, `too_many_hops`);
    /// `client_ip` is then the peer.
    pub client_ip_fallback: Option<&'static str>,
    /// CORS result on a route with a `cors` policy, for a request that sent
    /// an `Origin`.
    pub cors: Option<CorsOutcome>,
    pub method: &'a str,
    /// The request path without the query (`Uri::path`).
    pub path: &'a str,
    pub route_id: Option<&'a str>,
    pub backend_id: Option<&'a str>,
    pub upstream: Option<SocketAddr>,
    /// Status sent to the client; `None` if no response head was written.
    pub status: Option<u16>,
    /// Status the upstream answered with, if it answered.
    pub upstream_status: Option<u16>,
    /// Gateway error code; `None` when the upstream answered normally.
    pub error: Option<&'static str>,
    pub duration: Duration,
    /// Request start until `upstream_peer` returned (NFR-02 internal p99).
    pub pre_upstream: Option<Duration>,
    /// `upstream_peer` returned until the upstream response head arrived.
    pub upstream_time: Option<Duration>,
    pub bytes_in: u64,
    pub bytes_out: u64,
    pub stream: bool,
    pub deadline_exceeded: bool,
    /// Id of the JWT policy that authenticated the request (V4).
    pub jwt_policy: Option<&'a str>,
    /// How the caller was authenticated (`jwt`), when the request was
    /// authenticated, also when a later policy refused it (E2b1).
    pub auth_method: Option<&'static str>,
    /// The method-qualified consumer (`jwt:alice`), when the subject is a
    /// consumer id (lower-case letters, digits and `-`, at most 63
    /// characters). Written for every request a `jwt` policy authenticated,
    /// with or without an `identity` block. It
    /// is derived from the token's `sub` claim, which is personal data when
    /// the subjects are people: see the access-log notes in
    /// `docs/OPERATIONS.md`.
    pub consumer_id: Option<&'a str>,
    /// Identity header values dropped for size before forwarding (E2b1).
    pub identity_headers_dropped: u8,
    /// The policy and method of the authenticator the request met: the one
    /// that verified it, the one that refused it, or the first bound one
    /// when nothing was presented. Closed: policy ids and method names.
    pub auth_policy: Option<&'a str>,
    pub auth_attempt_method: Option<&'static str>,
    /// The credential's own id (an API key's lookup id, 16 characters).
    /// Never the key or any part of its secret half.
    pub credential_id: Option<&'a str>,
    pub policy: Option<PolicyOutcome>,
    pub plugin: Option<PluginOutcome>,
    /// The Python plugin binding that decided a failed, rejected, bypassed
    /// or overloaded outcome (`plugins[].id`).
    pub plugin_id: Option<&'a str>,
    /// Closed `plugin_error` value of the access log (spec §11.3).
    pub plugin_error: Option<PluginError>,
    /// The whole row-10 time (all plugins), set when the route binds a
    /// Python plugin.
    pub plugin_stage: Option<Duration>,
    /// One entry per Python call made for this request.
    pub python_calls: &'a [PythonCall],
    /// The request was sent a second time, on a new try, after a reused
    /// pooled upstream connection closed before answering (the gateway's
    /// only retry). The fields above describe the final try.
    pub retried: bool,
    /// Set when the matched route has a `url_rewrite` filter (E1b).
    pub rewrite: Option<RewriteObservation<'a>>,
    /// What the response cache did; `None` on a route that binds no
    /// `response_cache` policy (E4).
    pub cache: Option<CacheObservation>,
}

/// The cache's part of a request. `result` is `hit`, `miss`, `expired`,
/// `revalidated` or `bypass`; `reason` is a closed name of the design
/// (sections 7.1, 7.2 and 10.1), never derived from request data.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CacheObservation {
    pub result: &'static str,
    pub reason: Option<&'static str>,
    /// The `Age` of a hit.
    pub age_seconds: Option<u64>,
    /// How long the request waited behind another fill.
    pub wait: Option<Duration>,
}

/// What a `url_rewrite` did to this request: raw paths without the query,
/// and the rewritten host when `hostname` is set. The paths are meant to be
/// path-only, and `log_path` cuts at the first `?` as a guard, so a query
/// passed by mistake is still never logged.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RewriteObservation<'a> {
    pub original_path: &'a str,
    pub effective_path: &'a str,
    /// The validated rewrite hostname (`EffectiveRequest.host`: no port, no
    /// credentials), never the raw `Host` header of the request. It is logged
    /// as given.
    pub effective_host: Option<&'a str>,
}

/// Result of the route's native policies (V4). Reasons are a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PolicyOutcome {
    Allowed,
    /// JWT rejected; `reason` is a fixed code: `missing`, `invalid` (the
    /// token failed validation) or `identity` (the token is genuine, its
    /// identity claims cannot be read safely; E2b1).
    AuthRejected {
        reason: &'static str,
    },
    RateLimited,
    /// An `ip_access` policy refused the client (403 `ip_denied`).
    IpDenied,
    /// An `authorization` policy refused an authenticated caller (403
    /// `forbidden`).
    Forbidden,
    /// The policy could not decide (for example JWKS unavailable).
    Unavailable,
    /// A credential source needed for the decision is missing or too old: an
    /// API key set (`unavailable` or `stale_set`) or an unreachable
    /// introspection endpoint (`unavailable`). The response is 503.
    CredentialsUnavailable {
        reason: &'static str,
    },
}

impl PolicyOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            PolicyOutcome::Allowed => "allowed",
            PolicyOutcome::AuthRejected { .. } => "auth_rejected",
            PolicyOutcome::RateLimited => "rate_limited",
            PolicyOutcome::IpDenied => "ip_denied",
            PolicyOutcome::Forbidden => "forbidden",
            PolicyOutcome::Unavailable | PolicyOutcome::CredentialsUnavailable { .. } => {
                "unavailable"
            }
        }
    }
}

/// Result of the route's plugins (V5 Lua, C4 Python). Codes are a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PluginOutcome {
    Applied,
    /// The plugin failed; `code` is a fixed code such as `plugin_failed`,
    /// `plugin_timeout` or `plugin_unavailable`.
    Failed {
        code: &'static str,
    },
    Overloaded,
    /// A Python plugin answered with a valid reject.
    Rejected,
    /// A fail-open Python binding failed (`code` as for `Failed`) and the
    /// request continued without it.
    Bypassed {
        code: &'static str,
    },
}

impl PluginOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            PluginOutcome::Applied => "applied",
            PluginOutcome::Failed { .. } => "failed",
            PluginOutcome::Overloaded => "overloaded",
            PluginOutcome::Rejected => "rejected",
            PluginOutcome::Bypassed { .. } => "bypassed",
        }
    }
}

/// The `plugin_error` value of the access log (spec section 11.3). The set is
/// closed by type: a value outside it cannot be written.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PluginError {
    Timeout,
    Unavailable,
    Overloaded,
    InputTooLarge,
    ProtectedHeader,
    NotOwned,
    InvalidMutation,
    InvalidReject,
    EmptyResponse,
    GrpcInternal,
    GrpcUnknown,
    GrpcUnimplemented,
    GrpcOther,
}

impl PluginError {
    /// Every value, for tests that check a set against the spec.
    pub const ALL: [PluginError; 13] = [
        PluginError::Timeout,
        PluginError::Unavailable,
        PluginError::Overloaded,
        PluginError::InputTooLarge,
        PluginError::ProtectedHeader,
        PluginError::NotOwned,
        PluginError::InvalidMutation,
        PluginError::InvalidReject,
        PluginError::EmptyResponse,
        PluginError::GrpcInternal,
        PluginError::GrpcUnknown,
        PluginError::GrpcUnimplemented,
        PluginError::GrpcOther,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            PluginError::Timeout => "timeout",
            PluginError::Unavailable => "unavailable",
            PluginError::Overloaded => "overloaded",
            PluginError::InputTooLarge => "input_too_large",
            PluginError::ProtectedHeader => "protected_header",
            PluginError::NotOwned => "not_owned",
            PluginError::InvalidMutation => "invalid_mutation",
            PluginError::InvalidReject => "invalid_reject",
            PluginError::EmptyResponse => "empty_response",
            PluginError::GrpcInternal => "grpc_internal",
            PluginError::GrpcUnknown => "grpc_unknown",
            PluginError::GrpcUnimplemented => "grpc_unimplemented",
            PluginError::GrpcOther => "grpc_other",
        }
    }
}

/// One Python plugin call: the binding and the time from admission to the
/// answer, queue wait included.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PythonCall {
    pub plugin_id: String,
    pub duration: Duration,
}

/// CORS result of one request on a route that binds a `cors` policy (E1a).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CorsOutcome {
    /// Preflight answered 204.
    Preflight,
    /// Preflight answered 403 `cors_preflight_denied`.
    PreflightDenied,
    /// Actual request whose origin is allowed: CORS headers were sent.
    Allowed,
    /// Actual request whose origin is not allowed: no CORS headers.
    OriginNotAllowed,
}

impl CorsOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            CorsOutcome::Preflight => "preflight",
            CorsOutcome::PreflightDenied => "preflight_denied",
            CorsOutcome::Allowed => "allowed",
            CorsOutcome::OriginNotAllowed => "origin_not_allowed",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plugin_error_is_exactly_the_thirteen_spec_values_in_order() {
        let spelled: Vec<&str> = PluginError::ALL.iter().map(|e| e.as_str()).collect();
        assert_eq!(
            spelled,
            [
                "timeout",
                "unavailable",
                "overloaded",
                "input_too_large",
                "protected_header",
                "not_owned",
                "invalid_mutation",
                "invalid_reject",
                "empty_response",
                "grpc_internal",
                "grpc_unknown",
                "grpc_unimplemented",
                "grpc_other",
            ]
        );
    }

    #[test]
    fn all_lists_every_variant_once() {
        // An exhaustive match: adding a variant stops this compiling until
        // the arm, and then `ALL`, are updated.
        for e in PluginError::ALL {
            let index = match e {
                PluginError::Timeout => 0,
                PluginError::Unavailable => 1,
                PluginError::Overloaded => 2,
                PluginError::InputTooLarge => 3,
                PluginError::ProtectedHeader => 4,
                PluginError::NotOwned => 5,
                PluginError::InvalidMutation => 6,
                PluginError::InvalidReject => 7,
                PluginError::EmptyResponse => 8,
                PluginError::GrpcInternal => 9,
                PluginError::GrpcUnknown => 10,
                PluginError::GrpcUnimplemented => 11,
                PluginError::GrpcOther => 12,
            };
            assert_eq!(PluginError::ALL[index], e);
        }
    }
}
