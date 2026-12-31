//! Runtime side of the ZAAF Gracia data plane: immutable snapshots, the
//! capability gate for `serve`, and the Pingora request path.

mod access_log;
mod cache;
mod capability;
mod cert_cell;
mod client_auth;
mod client_ip;
mod cors;
mod deadline;
mod events;
mod generation;
mod health;
mod identity_headers;
mod introspection;
mod introspection_http;
mod jwks_refresh;
mod lifecycle;
mod limits;
mod pingora_log;
mod plugin_step;
mod policy_step;
mod proxy;
pub mod python_plugin;
mod python_set;
mod reload;
mod restart;
mod rewrite;
mod serve_gate;
mod server;
mod snapshot;
mod telemetry;
mod tls;
mod weighted;

pub use access_log::{ACCESS_LOG_THREAD, AccessLog};
pub use cache::admin::{
    CacheExplain, CacheStatus, FlushOutcome, RouteStatus, cache_maintenance, cache_status,
    explain_cache, flush_cache, register_cache_metrics,
};
pub use capability::{
    AUTHORIZATION_NOT_BOUND, CAPABILITY_UNAVAILABLE, CREDENTIAL_STALE_ACCEPT,
    CREDENTIALS_NOT_PERSISTED, METRICS_EXPOSED, Mode, NO_ROUTES, NOT_ENFORCED, PLUGIN_PAYLOAD_RISK,
    PLUGIN_SERVER_CAPACITY, TLS_KEY_FILE_IN_MANAGED_MODE, admin_warnings, authorization_warnings,
    credential_cache_warnings, credential_warnings, managed_warnings, no_routes_warning,
    startup_warnings, telemetry_warnings, unavailable_capabilities, unavailable_capabilities_in,
};
pub use cert_cell::{
    CellAccept, CertCell, LeafMaterial, ListenerCerts, RegisteredCells, Staged, listener_certs,
};
pub use client_auth::{
    ClientAuthAccept, MAX_CA_CERTS, TrustBundle, TrustCell, harden, read_certificate,
};
pub use deadline::{DEADLINE_EXCEEDED, Deadline};
pub use events::{
    Level, NoTelemetry, Telemetry, emit, emit_lifecycle, install_sink, level, set_level,
};
pub use generation::{
    DRAIN_GRACE, Generation, GenerationTracker, JANITOR_TICK, Prepared, RETAINED_LIMIT, Reset,
    RetainedInfo, prepare_generation, spawn_janitor, wait_for_jwks,
};
pub use health::{
    Admission, Admitted, BackendHealthStatus, Cause, Chosen, EndpointState, EndpointStatus,
    EndpointView, HEALTH_THREAD, HealthProbes, HealthReset, HealthSelector, HealthTicket, Jitter,
    MAX_PROBE_HEAD_BYTES, MAX_PROBES_IN_FLIGHT, NO_HEALTHY_UPSTREAM, PassiveOutcome, PingoraProber,
    ProbeTarget, Prober, Reason, SplitMix, Transition, UpstreamHealth,
};
pub use introspection::{
    Answer as IntrospectionAnswer, CallError as IntrospectionCallError,
    Client as IntrospectionClient, IntrospectionSet, Transport as IntrospectionTransport, outcome,
};
pub use introspection_http::HttpsTransport;
pub use jwks_refresh::{JWKS_REFRESH_THREAD, JwksRefreshers};
pub use lifecycle::{Drain, GENERATION_DRAINED, Lifecycle};
pub use limits::{InFlight, InFlightPermit, request_head_bytes};
pub use pingora_log::install_pingora_log;
pub use plugin_step::{PLUGIN_INVALID, PLUGIN_UNAVAILABLE, PluginSet};
pub use proxy::{GatewayProxy, RequestCtx, classify};
pub use python_set::{PythonReset, PythonSet, PythonStep};
pub use reload::{
    ActiveInfo, BytesLoader, JWKS_PREFETCH, Loaded, Loader, PREPARE_TIMEOUT, PrepareFn,
    ReloadOutcome, ReloadReport, Reloader, ReloaderParts, RestartCheck, SecretsFingerprint,
    Trigger, secrets_fingerprint,
};
pub use restart::{RESTART_REQUIRED, restart_required, restart_required_managed};
pub use serve_gate::{CONFIG_STALE, ServeGate, serve_gate};
pub use server::{
    GRACE_PERIOD_SECONDS, NoUpgradeShutdown, SHUTDOWN_TIMEOUT_SECONDS, ServerHooks, build_server,
    run_args,
};
pub use snapshot::{
    ENDPOINT_UNRESOLVED, NoHealthyUpstream, Snapshot, SnapshotStore, StaleGeneration, Upstream,
};
pub use telemetry::GatewayTelemetry;
pub use tls::{
    CaBundle, TLS_INVALID, TLS_UNAVAILABLE, listener_certificate_not_after, listener_tls,
    listener_tls_with,
};
pub use weighted::WeightedCursor;
