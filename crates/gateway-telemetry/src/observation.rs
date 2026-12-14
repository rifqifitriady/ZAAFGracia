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
    pub client_ip: Option<IpAddr>,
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
    pub policy: Option<PolicyOutcome>,
    pub plugin: Option<PluginOutcome>,
    /// The request was sent a second time, on a new try, after a reused
    /// pooled upstream connection closed before answering (the gateway's
    /// only retry). The fields above describe the final try.
    pub retried: bool,
}

/// Result of the route's native policies (V4). Reasons are a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PolicyOutcome {
    Allowed,
    /// JWT rejected; `reason` is a fixed code such as `missing`, `invalid`,
    /// `expired`, `unknown_kid`.
    AuthRejected {
        reason: &'static str,
    },
    RateLimited,
    /// The policy could not decide (for example JWKS unavailable).
    Unavailable,
}

impl PolicyOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            PolicyOutcome::Allowed => "allowed",
            PolicyOutcome::AuthRejected { .. } => "auth_rejected",
            PolicyOutcome::RateLimited => "rate_limited",
            PolicyOutcome::Unavailable => "unavailable",
        }
    }
}

/// Result of the route's Lua plugins (V5). Codes are a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PluginOutcome {
    Applied,
    /// The plugin failed; `code` is a fixed code such as `plugin_failed`.
    Failed {
        code: &'static str,
    },
    Overloaded,
}

impl PluginOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            PluginOutcome::Applied => "applied",
            PluginOutcome::Failed { .. } => "failed",
            PluginOutcome::Overloaded => "overloaded",
        }
    }
}
