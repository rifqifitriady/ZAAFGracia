//! The opt-in local response cache (E4a): public `GET` and `HEAD` answers kept
//! in memory under strict byte and entry caps. The decisions are pure
//! functions (`eligibility`, `admission`, `key`) so `gatewayd explain` and the
//! tests use the code the request path runs; `store` is the one stateful part.

// The request path uses every decision function. What is still unused is in
// `store`: the janitor's sweep and shrink steps, the per-route and fill
// accessors and counters that the janitor and the status report read.
#![allow(dead_code)]

pub(crate) mod admission;
pub(crate) mod eligibility;
pub(crate) mod hooks;
pub(crate) mod key;
pub(crate) mod route;
pub(crate) mod store;

/// Why a request did not use the cache. A closed set: it is the `cache_reason`
/// of the access log and a metric label, so a value is never derived from
/// request data.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Bypass {
    Method,
    Stream,
    RequestBody,
    Range,
    Precondition,
    RequestNoStore,
    Authorization,
    Cookie,
    Origin,
    ListedHeader,
    UnknownHeader,
    QueryCredential,
    MethodOverride,
    HostMismatch,
    VaryValueTooLong,
    AcceptEncoding,
    PartitionUnavailable,
    PredictedUncacheable,
}

impl Bypass {
    #[cfg(test)]
    pub const ALL: [Bypass; 18] = [
        Bypass::Method,
        Bypass::Stream,
        Bypass::RequestBody,
        Bypass::Range,
        Bypass::Precondition,
        Bypass::RequestNoStore,
        Bypass::Authorization,
        Bypass::Cookie,
        Bypass::Origin,
        Bypass::ListedHeader,
        Bypass::UnknownHeader,
        Bypass::QueryCredential,
        Bypass::MethodOverride,
        Bypass::HostMismatch,
        Bypass::VaryValueTooLong,
        Bypass::AcceptEncoding,
        Bypass::PartitionUnavailable,
        Bypass::PredictedUncacheable,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            Bypass::Method => "method",
            Bypass::Stream => "stream",
            Bypass::RequestBody => "request_body",
            Bypass::Range => "range",
            Bypass::Precondition => "precondition",
            Bypass::RequestNoStore => "request_no_store",
            Bypass::Authorization => "authorization",
            Bypass::Cookie => "cookie",
            Bypass::Origin => "origin",
            Bypass::ListedHeader => "listed_header",
            Bypass::UnknownHeader => "unknown_header",
            Bypass::QueryCredential => "query_credential",
            Bypass::MethodOverride => "method_override",
            Bypass::HostMismatch => "host_mismatch",
            Bypass::VaryValueTooLong => "vary_value_too_long",
            Bypass::AcceptEncoding => "accept_encoding",
            Bypass::PartitionUnavailable => "partition_unavailable",
            Bypass::PredictedUncacheable => "predicted_uncacheable",
        }
    }
}

/// Why a response was not stored. Closed, like `Bypass`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum NotStored {
    Status,
    SetCookie,
    NoStore,
    Private,
    ZeroTtl,
    NoTtl,
    VaryStar,
    VaryUnsupported,
    CorsReflected,
    StreamingResponse,
    ContentRange,
    Unframed,
    AmbiguousFraming,
    UpstreamAge,
    HeadTooLarge,
    TooLarge,
    TooLargeStreamed,
    Incomplete,
    FillBudget,
    Flushed,
    Fingerprint,
    StorageError,
    Uncacheable304,
    EncodingNotAccepted,
    /// A request that waited for a fill that was abandoned or never became
    /// usable, or whose wait ran out, goes upstream without the cache.
    LockGiveUp,
    /// A request that waited behind fills until Pingora's retry limit.
    LockRetryLimit,
}

impl NotStored {
    pub const ALL: [NotStored; 26] = [
        NotStored::Status,
        NotStored::SetCookie,
        NotStored::NoStore,
        NotStored::Private,
        NotStored::ZeroTtl,
        NotStored::NoTtl,
        NotStored::VaryStar,
        NotStored::VaryUnsupported,
        NotStored::CorsReflected,
        NotStored::StreamingResponse,
        NotStored::ContentRange,
        NotStored::Unframed,
        NotStored::AmbiguousFraming,
        NotStored::UpstreamAge,
        NotStored::HeadTooLarge,
        NotStored::TooLarge,
        NotStored::TooLargeStreamed,
        NotStored::Incomplete,
        NotStored::FillBudget,
        NotStored::Flushed,
        NotStored::Fingerprint,
        NotStored::StorageError,
        NotStored::Uncacheable304,
        NotStored::EncodingNotAccepted,
        NotStored::LockGiveUp,
        NotStored::LockRetryLimit,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            NotStored::Status => "status",
            NotStored::SetCookie => "set_cookie",
            NotStored::NoStore => "no_store",
            NotStored::Private => "private",
            NotStored::ZeroTtl => "zero_ttl",
            NotStored::NoTtl => "no_ttl",
            NotStored::VaryStar => "vary_star",
            NotStored::VaryUnsupported => "vary_unsupported",
            NotStored::CorsReflected => "cors_reflected",
            NotStored::StreamingResponse => "streaming_response",
            NotStored::ContentRange => "content_range",
            NotStored::Unframed => "unframed",
            NotStored::AmbiguousFraming => "ambiguous_framing",
            NotStored::UpstreamAge => "upstream_age",
            NotStored::HeadTooLarge => "head_too_large",
            NotStored::TooLarge => "too_large",
            NotStored::TooLargeStreamed => "too_large_streamed",
            NotStored::Incomplete => "incomplete",
            NotStored::FillBudget => "fill_budget",
            NotStored::Flushed => "flushed",
            NotStored::Fingerprint => "fingerprint",
            NotStored::StorageError => "storage_error",
            NotStored::Uncacheable304 => "uncacheable_304",
            NotStored::EncodingNotAccepted => "encoding_not_accepted",
            NotStored::LockGiveUp => "lock_give_up",
            NotStored::LockRetryLimit => "lock_retry_limit",
        }
    }

    /// The reasons the predictor may remember (design section 7.6): a
    /// repeat of the same request would get the same answer. `status` is not
    /// among them, so a transient 5xx never switches coalescing off.
    pub fn is_stable(self) -> bool {
        matches!(
            self,
            NotStored::TooLarge
                | NotStored::TooLargeStreamed
                | NotStored::SetCookie
                | NotStored::Private
                | NotStored::NoStore
                | NotStored::ZeroTtl
                | NotStored::NoTtl
                | NotStored::VaryStar
                | NotStored::VaryUnsupported
                | NotStored::CorsReflected
                | NotStored::StreamingResponse
                | NotStored::ContentRange
                | NotStored::Unframed
                | NotStored::AmbiguousFraming
                | NotStored::HeadTooLarge
        )
    }

    /// The reason for a stable name, for the predictor's skip function.
    pub fn stable_name(name: &str) -> bool {
        Self::ALL
            .iter()
            .any(|reason| reason.as_str() == name && reason.is_stable())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[test]
    fn reason_names_are_unique_lowercase_tokens() {
        let bypass: HashSet<_> = Bypass::ALL.iter().map(|r| r.as_str()).collect();
        assert_eq!(bypass.len(), Bypass::ALL.len());
        let stored: HashSet<_> = NotStored::ALL.iter().map(|r| r.as_str()).collect();
        assert_eq!(stored.len(), NotStored::ALL.len());
        for name in bypass.iter().chain(stored.iter()) {
            assert!(
                name.bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
            );
        }
    }

    #[test]
    fn only_stable_reasons_are_remembered_by_the_predictor() {
        for name in [
            "status",
            "incomplete",
            "fill_budget",
            "flushed",
            "fingerprint",
            "storage_error",
            "uncacheable_304",
            "encoding_not_accepted",
            "lock_give_up",
            "lock_retry_limit",
        ] {
            assert!(!NotStored::stable_name(name), "{name}");
        }
        for name in [
            "too_large",
            "too_large_streamed",
            "set_cookie",
            "private",
            "no_store",
            "zero_ttl",
            "no_ttl",
            "vary_star",
            "vary_unsupported",
            "cors_reflected",
            "streaming_response",
            "content_range",
            "unframed",
            "ambiguous_framing",
            "head_too_large",
        ] {
            assert!(NotStored::stable_name(name), "{name}");
        }
        assert!(!NotStored::stable_name("unknown"));
    }
}
