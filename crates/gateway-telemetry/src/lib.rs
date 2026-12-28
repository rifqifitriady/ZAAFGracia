//! Telemetry for the ZAAF Gracia data plane: one `Observation` per request
//! feeds both the Prometheus metrics registry and the JSON access log.
//!
//! This crate has no Pingora dependency. Labels are configuration ids or
//! closed enums only; paths, queries, IPs, tokens and subjects never become
//! labels.

mod logs;
mod metrics;
mod observation;
mod redaction;
mod server;

pub use logs::{LogLevel, access_line, should_log};
pub use metrics::{MAX_SERIES, Metrics, OTHER, StreamGuard, UNMATCHED};
pub use observation::{
    CacheObservation, CorsOutcome, Observation, PluginError, PluginOutcome, PolicyOutcome,
    PythonCall, RewriteObservation,
};
pub use redaction::{MAX_LOGGED_PATH_BYTES, log_path};
pub use server::{Handler, HttpServer, METRICS_THREAD, MetricsServer, Reply};
