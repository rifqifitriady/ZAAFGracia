//! What a failed plugin call is called to the client, in the log and to the
//! circuit (spec §11.1).

use std::error::Error as _;

use gateway_telemetry::PluginError;
use tonic::{Code, Status};

/// How one failed call is reported: the client status and code, the closed
/// `plugin_error` value of the access log, and whether the circuit counts it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CallError {
    pub status: u16,
    pub code: &'static str,
    pub error: PluginError,
    pub counted: bool,
}

impl CallError {
    pub const OVERLOADED: Self =
        Self::new(503, "plugin_overloaded", PluginError::Overloaded, false);
    pub const TIMEOUT: Self = Self::new(503, "plugin_timeout", PluginError::Timeout, true);
    /// The route's own deadline ran out before the RPC could be sent, or while
    /// the call waited for a slot. The server was never given a chance, so
    /// this says nothing about its health and the circuit does not count it.
    pub const ROUTE_TIMEOUT: Self = Self::new(503, "plugin_timeout", PluginError::Timeout, false);
    pub const UNAVAILABLE: Self =
        Self::new(503, "plugin_unavailable", PluginError::Unavailable, true);
    pub const INPUT_TOO_LARGE: Self = Self::failed(PluginError::InputTooLarge, false);
    pub const EMPTY_RESPONSE: Self = Self::failed(PluginError::EmptyResponse, false);
    pub const PROTECTED_HEADER: Self = Self::failed(PluginError::ProtectedHeader, false);
    pub const NOT_OWNED: Self = Self::failed(PluginError::NotOwned, false);
    pub const INVALID_MUTATION: Self = Self::failed(PluginError::InvalidMutation, false);
    pub const INVALID_REJECT: Self = Self::failed(PluginError::InvalidReject, false);

    const fn new(status: u16, code: &'static str, error: PluginError, counted: bool) -> Self {
        Self {
            status,
            code,
            error,
            counted,
        }
    }

    /// A 500 `plugin_failed` with this `plugin_error`.
    pub const fn failed(error: PluginError, counted: bool) -> Self {
        Self::new(500, "plugin_failed", error, counted)
    }
}

/// True when tonic's own client timer expired: the status source chain holds
/// a `tonic::TimeoutExpired`. Checked before `is_transport`, because that
/// status is `Cancelled` and carries a source.
fn is_client_timeout(status: &Status) -> bool {
    let mut source = status.source();
    while let Some(error) = source {
        if error.is::<tonic::TimeoutExpired>() {
            return true;
        }
        source = error.source();
    }
    false
}

/// True when the status describes the connection, not the plugin: tonic
/// keeps the transport error as the status source, while a status the server
/// sent (or a reply that did not decode) has none. This is the one place that
/// relies on it (verified by the spike in `tests/python_plugin.rs`). A client
/// timeout is excluded by the caller, which tests `is_client_timeout` first.
fn is_transport(status: &Status) -> bool {
    matches!(
        status.code(),
        Code::Unknown | Code::Internal | Code::Cancelled | Code::Unavailable
    ) && status.source().is_some()
}

/// The §11.1 table. The status message is never read.
pub fn map_status(status: &Status) -> CallError {
    match status.code() {
        Code::DeadlineExceeded => CallError::TIMEOUT,
        _ if is_client_timeout(status) => CallError::TIMEOUT,
        Code::Unavailable => CallError::UNAVAILABLE,
        _ if is_transport(status) => CallError::UNAVAILABLE,
        Code::ResourceExhausted => CallError::OVERLOADED,
        Code::Unknown => CallError::failed(PluginError::GrpcUnknown, true),
        Code::Internal => CallError::failed(PluginError::GrpcInternal, true),
        Code::Unimplemented => CallError::failed(PluginError::GrpcUnimplemented, true),
        _ => CallError::failed(PluginError::GrpcOther, false),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mapped(status: Status) -> (u16, &'static str, &'static str, bool) {
        let e = map_status(&status);
        (e.status, e.code, e.error.as_str(), e.counted)
    }

    #[test]
    fn the_status_table_of_the_spec() {
        use Code::*;
        let table = [
            (DeadlineExceeded, (503, "plugin_timeout", "timeout", true)),
            (
                Unavailable,
                (503, "plugin_unavailable", "unavailable", true),
            ),
            (
                ResourceExhausted,
                (503, "plugin_overloaded", "overloaded", false),
            ),
            (Unknown, (500, "plugin_failed", "grpc_unknown", true)),
            (Internal, (500, "plugin_failed", "grpc_internal", true)),
            (
                Unimplemented,
                (500, "plugin_failed", "grpc_unimplemented", true),
            ),
            (InvalidArgument, (500, "plugin_failed", "grpc_other", false)),
            (
                PermissionDenied,
                (500, "plugin_failed", "grpc_other", false),
            ),
            (OutOfRange, (500, "plugin_failed", "grpc_other", false)),
            (Cancelled, (500, "plugin_failed", "grpc_other", false)),
        ];
        for (code, expected) in table {
            assert_eq!(
                mapped(Status::new(code, "plugin text")),
                expected,
                "{code:?}"
            );
        }
    }

    #[test]
    fn a_transport_failure_is_unavailable_whatever_its_code() {
        // `Status::from_error` keeps the cause as the status source, as tonic
        // does for a connection that closed or failed.
        let cause = Box::new(std::io::Error::other("connection closed"));
        let status = Status::from_error(cause);
        assert!(status.source().is_some());
        assert_eq!(
            mapped(status),
            (503, "plugin_unavailable", "unavailable", true)
        );
    }

    #[test]
    fn every_code_of_the_transport_list_is_unavailable_with_a_source_and_not_without() {
        for code in [
            Code::Unknown,
            Code::Internal,
            Code::Cancelled,
            Code::Unavailable,
        ] {
            let mut with_source = Status::new(code, "closed");
            with_source.set_source(std::sync::Arc::new(std::io::Error::other("reset")));
            assert!(is_transport(&with_source), "{code:?} with a source");
            assert_eq!(
                mapped(with_source),
                (503, "plugin_unavailable", "unavailable", true),
                "{code:?}"
            );
            // The server sent this status: no source, so it is not transport.
            assert!(
                !is_transport(&Status::new(code, "from the plugin")),
                "{code:?}"
            );
        }
        // A code outside the list is never transport, source or not.
        let mut other = Status::new(Code::InvalidArgument, "x");
        other.set_source(std::sync::Arc::new(std::io::Error::other("reset")));
        assert!(!is_transport(&other));
        assert_eq!(mapped(other), (500, "plugin_failed", "grpc_other", false));
    }

    #[test]
    fn tonics_own_timeout_is_a_timeout_even_though_it_carries_a_source() {
        // tonic reports its client timer as `Cancelled "Timeout expired"` and
        // keeps the `TimeoutExpired` error as the status source, so it looks
        // like a transport failure unless it is recognised first.
        let mut status = Status::cancelled("Timeout expired");
        status.set_source(std::sync::Arc::new(tonic::TimeoutExpired(())));
        assert!(status.source().is_some());
        assert_eq!(mapped(status), (503, "plugin_timeout", "timeout", true));
    }

    #[test]
    fn a_route_timeout_looks_like_a_timeout_but_is_not_counted() {
        assert_eq!(
            (
                CallError::ROUTE_TIMEOUT.status,
                CallError::ROUTE_TIMEOUT.code,
                CallError::ROUTE_TIMEOUT.error.as_str()
            ),
            (
                CallError::TIMEOUT.status,
                CallError::TIMEOUT.code,
                CallError::TIMEOUT.error.as_str()
            )
        );
        assert_eq!(
            (CallError::TIMEOUT.counted, CallError::ROUTE_TIMEOUT.counted),
            (true, false)
        );
    }

    #[test]
    fn the_mapping_never_carries_the_plugins_message() {
        let e = map_status(&Status::new(Code::Internal, "secret-canary"));
        assert!(!format!("{e:?}").contains("secret-canary"));
    }

    /// The `plugin_error` of the access log is a closed set (spec section
    /// 11.3). `PluginError` closes it by type; this checks the spelling of the
    /// 13 values and that every mapped status stays inside the set.
    #[test]
    fn every_reported_plugin_error_is_in_the_closed_log_set() {
        const SPEC: [&str; 13] = [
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
        ];
        let spelled: Vec<&str> = PluginError::ALL.iter().map(|e| e.as_str()).collect();
        assert_eq!(spelled, SPEC);
        let named = [
            CallError::OVERLOADED,
            CallError::TIMEOUT,
            CallError::ROUTE_TIMEOUT,
            CallError::UNAVAILABLE,
            CallError::INPUT_TOO_LARGE,
            CallError::EMPTY_RESPONSE,
            CallError::PROTECTED_HEADER,
            CallError::NOT_OWNED,
            CallError::INVALID_MUTATION,
            CallError::INVALID_REJECT,
        ];
        for e in named {
            assert!(PluginError::ALL.contains(&e.error), "{:?}", e.error);
        }
        for code in [
            Code::Ok,
            Code::Cancelled,
            Code::Unknown,
            Code::InvalidArgument,
            Code::DeadlineExceeded,
            Code::NotFound,
            Code::AlreadyExists,
            Code::PermissionDenied,
            Code::ResourceExhausted,
            Code::FailedPrecondition,
            Code::Aborted,
            Code::OutOfRange,
            Code::Unimplemented,
            Code::Internal,
            Code::Unavailable,
            Code::DataLoss,
            Code::Unauthenticated,
        ] {
            for status in [Status::new(code, "text"), {
                let mut s = Status::new(code, "text");
                s.set_source(std::sync::Arc::new(std::io::Error::other("reset")));
                s
            }] {
                let e = map_status(&status);
                assert!(PluginError::ALL.contains(&e.error), "{code:?}");
            }
        }
    }
}
