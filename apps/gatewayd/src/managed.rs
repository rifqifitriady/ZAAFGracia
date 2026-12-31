//! `gatewayd serve --managed BOOTSTRAP.json` and `gatewayd check --managed`
//! (C2 spec §3). The bootstrap names the control plane, the identity files,
//! the admin socket and the metrics address; listeners and routes come only
//! from snapshots.
//!
//! Startup: bootstrap and identity, admin socket and metrics, the
//! distribution client, `READY=1`. Until a snapshot is active no listener is
//! bound and readiness is 503 `no_snapshot`. The first snapshot runs the
//! standalone startup steps on the `managed-apply` thread; the main thread
//! then serves it and the ACK goes out once every listener accepts. Later
//! snapshots go through `Reloader::apply_snapshot`.

use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use gateway_config::{CompileContext, CompiledConfig, Problem, SecretBundle};
use gateway_distribution::bootstrap::{self, Bootstrap, BootstrapError};
use gateway_distribution::cache::{self, Cache};
use gateway_distribution::client::{self, ClientConfig, ClientHandle, Startup};
use gateway_distribution::clock::SystemClock;
use gateway_distribution::identity::{self, IdentityError, now_ms};
use gateway_distribution::paths::PathPolicy;
use gateway_distribution::staleness::{MONITOR_TICK, Monitor, Persist, Persisted, Staleness};
use gateway_distribution::status::Settings;
use gateway_distribution::{
    Apply, ApplyFailure, ApplyOutcome, EventLevel, Events, ManagedStatus, SourceKind,
    VerifiedSnapshot,
};
use gateway_runtime::{
    AccessLog, Level, Loaded, METRICS_EXPOSED, Mode, PREPARE_TIMEOUT, ReloadOutcome, Reloader,
    SecretsFingerprint, TLS_KEY_FILE_IN_MANAGED_MODE, Trigger, credential_cache_warnings, emit,
    emit_lifecycle, managed_warnings, secrets_fingerprint, serve_gate, set_level, startup_warnings,
    unavailable_capabilities_in,
};
use gateway_telemetry::{Handler, HttpServer, Metrics, Reply};
use serde_json::json;
use tokio::signal::unix::{SignalKind, signal};

use crate::cli::{Output, ServeArgs};
use crate::secret_pins::HeldPins;
use crate::serve::{
    self, ACCESS_LOG_CAPACITY, CAPABILITIES, FirstGeneration, GenerationRun,
    MANAGED_ONLY_CAPABILITIES, SIGNAL_UNAVAILABLE,
};
use crate::{admin, config_file, exit, harden, output, sighup};

/// How long SIGTERM or SIGINT before the first snapshot may take to close
/// the stream; the process then exits 0 (within 1 s in total).
const STOP_WITHIN: Duration = Duration::from_millis(500);
const WAIT_TICK: Duration = Duration::from_millis(50);
/// Bootstrap fields named in startup problems.
const BOOTSTRAP_ADMIN_POINTER: &str = "/admin/socket_path";
const BOOTSTRAP_METRICS_POINTER: &str = "/telemetry/metrics_address";
const BOOTSTRAP_HEALTH_POINTER: &str = "/health/address";
/// `health.address` cannot be bound: exit 3 (C3 spec §10.1).
pub(crate) const HEALTH_ENDPOINT_UNAVAILABLE: &str = "HEALTH_ENDPOINT_UNAVAILABLE";
/// The readiness endpoint's thread.
const HEALTH_THREAD: &str = "health";

fn bootstrap_exit(error: &BootstrapError) -> u8 {
    match error {
        BootstrapError::Unreadable(_) => exit::IO,
        BootstrapError::Invalid(_) => exit::CONFIG,
    }
}

fn identity_exit(error: &IdentityError) -> u8 {
    match error {
        IdentityError::Unavailable(_) => exit::IO,
        IdentityError::Invalid(_) => exit::CONFIG,
    }
}

/// Bootstrap, identity and CA bundle, with the startup exit codes of §3.1.
fn load_all(path: &Path, output: Output) -> Result<(Bootstrap, identity::Identity), u8> {
    let bootstrap = bootstrap::load(path).map_err(|error| {
        output::problems(output, &error.problems());
        bootstrap_exit(&error)
    })?;
    let identity = identity::load(&bootstrap.certificate_file, &bootstrap.private_key_file)
        .map_err(|error| {
            output::problems(output, std::slice::from_ref(error.problem()));
            identity_exit(&error)
        })?;
    identity::load_trust(&bootstrap.ca_file).map_err(|error| {
        output::problems(output, std::slice::from_ref(error.problem()));
        identity_exit(&error)
    })?;
    Ok((bootstrap, identity))
}

/// `gatewayd check --managed FILE`: no network access, nothing created or
/// bound; the cache directory is checked as startup checks it.
pub fn check(path: &Path, output: Output) -> u8 {
    let (bootstrap, identity) = match load_all(path, output) {
        Ok(loaded) => loaded,
        Err(code) => return code,
    };
    if bootstrap.cache.enabled
        && let Err(problem) = cache::check_directory(&bootstrap.cache.directory, false)
    {
        output::problems(output, &[problem]);
        return exit::CONFIG;
    }
    match output {
        Output::Json => output::json(&json!({
            "valid": true,
            "node_id": identity.node_id,
            "serial": identity.serial,
            "not_after_ms": identity.not_after_ms,
            "endpoint": bootstrap.endpoint,
            "server_name": bootstrap.server_name,
        })),
        Output::Text => println!(
            "managed bootstrap is valid: node `{}`, control plane {}",
            identity.node_id, bootstrap.endpoint
        ),
    }
    exit::OK
}

fn warn_line(event: &str, fields: serde_json::Value) {
    let mut line = json!({ "level": "warn", "event": event });
    if let (Some(line), Some(fields)) = (line.as_object_mut(), fields.as_object()) {
        line.extend(fields.clone());
    }
    eprintln!("{line}");
}

fn events() -> Events {
    Arc::new(|level, event, fields| {
        let level = match level {
            EventLevel::Error => Level::Error,
            EventLevel::Warn => Level::Warn,
            EventLevel::Info => Level::Info,
            EventLevel::Debug => Level::Debug,
        };
        emit(level, event, fields);
    })
}

/// The names a managed node enforces: the common list and the managed-only ones.
fn capability_names() -> Vec<&'static str> {
    CAPABILITIES
        .iter()
        .chain(MANAGED_ONLY_CAPABILITIES.iter())
        .copied()
        .collect()
}

/// The capability list a managed node enforces and sends in `Hello`.
fn capabilities() -> Vec<String> {
    capability_names().into_iter().map(str::to_string).collect()
}

/// The cache, or `None` with `cache.enabled: false`. The directory is
/// checked (and created when its parent exists) before anything binds.
fn open_cache(bootstrap: &Bootstrap, node_id: &str) -> Result<Option<Arc<Cache>>, Problem> {
    if !bootstrap.cache.enabled {
        return Ok(None);
    }
    Cache::open(
        &bootstrap.cache.directory,
        node_id,
        env!("CARGO_PKG_VERSION"),
        capabilities(),
        SystemClock::shared(),
        events(),
    )
    .map(|cache| {
        let cache = cache.with_source(bootstrap.source);
        // The fence and the revocations of the previous run go back into the
        // registry before the first message of this one.
        gateway_distribution::credentials::restore_process_fences(&cache);
        Some(Arc::new(cache))
    })
}

/// C3 spec §10.4 step 1: what the cache gives startup. The persisted last
/// contact becomes the staleness anchor (clamped to now when in the future).
fn load_startup(
    cache: Option<&Cache>,
    status: &ManagedStatus,
    staleness: &Staleness,
    wait: Duration,
) -> Startup {
    let Some(cache) = cache else {
        return Startup::default();
    };
    let load = cache.load();
    status.cache_loaded(&load);
    if let Some(contact) = load.last_contact_ms {
        staleness.restore(contact);
    }
    Startup {
        floor: load.revision,
        cached: load.snapshot,
        wait,
    }
}

/// `contact.v1` for the serving revision's source; nothing while nothing
/// serves (C3 spec §10.2, plan decision 7). The `managed-contact` monitor is
/// the only writer of `contact.v1`. Only `Failed` holds the next write off
/// for 60 s: a `Skipped` write is tried again on the next tick, so the first
/// one after a revision starts serving is not delayed. A write that fails
/// logs `cache_write_failed{file: "contact.v1", io}` once per streak of
/// failures (the next success starts a new streak), so an operator hears
/// about a full or read-only cache directory between publishes; a failing
/// write only shortens the time left after a restart (fail-safe).
fn persist_contact(
    cache: Option<Arc<Cache>>,
    status: Arc<ManagedStatus>,
    events: Events,
) -> Persist {
    let failing = AtomicBool::new(false);
    Box::new(move |wall_ms| match (&cache, status.active_source()) {
        (Some(cache), Some(source)) => match cache.store_contact(&source, wall_ms) {
            Ok(()) => {
                failing.store(false, Ordering::Relaxed);
                Persisted::Written
            }
            Err(error) => {
                if !failing.swap(true, Ordering::Relaxed) {
                    events(
                        EventLevel::Warn,
                        "cache_write_failed",
                        json!({ "file": "contact.v1", "io": error.kind().to_string() }),
                    );
                }
                Persisted::Failed
            }
        },
        _ => Persisted::Skipped, // nothing serves (plan decision 7), or no cache
    })
}

/// `GET /health/ready` and `/health/live` on `health.address`, with the
/// admin socket's codes and bodies (C3 spec §10.7).
fn start_health(address: SocketAddr, admin: Arc<admin::AdminState>) -> Result<HttpServer, Problem> {
    let handler: Handler = Arc::new(move |path| {
        admin::health(&admin, path).map(|(status, body)| Reply {
            status,
            content_type: "application/json",
            body: body.to_string(),
        })
    });
    HttpServer::start(address, HEALTH_THREAD, handler).map_err(|error| {
        Problem::new(
            HEALTH_ENDPOINT_UNAVAILABLE,
            BOOTSTRAP_HEALTH_POINTER,
            format!("cannot bind the readiness endpoint: {}", error.kind()),
        )
    })
}

/// Gauges `managed_connected`, `managed_epoch`, `managed_generation`,
/// `managed_stale`, `managed_last_contact_age_seconds`,
/// `managed_max_stale_seconds`, `managed_serving_from_cache`,
/// `managed_identity_not_after_seconds`; counters
/// `managed_apply_total{result}`, `managed_reconnects_total` and
/// `managed_cache_writes_total{result}`.
fn register_metrics(metrics: &Metrics, status: &Arc<ManagedStatus>) {
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_connected",
        "1 while the control-plane stream is open.",
        move || f64::from(u8::from(s.is_connected())),
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_epoch",
        "Epoch of the active control-plane revision (0 before one).",
        move || s.active_numbers().0 as f64,
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_generation",
        "Generation of the active control-plane revision (0 before one).",
        move || s.active_numbers().1 as f64,
    );
    let s = Arc::clone(status);
    metrics.register_labelled_counter(
        "managed_apply_total",
        "Snapshots answered, by result.",
        "result",
        move || {
            vec![
                ("ack".into(), s.apply_ack.load(Ordering::Relaxed) as f64),
                ("nack".into(), s.apply_nack.load(Ordering::Relaxed) as f64),
            ]
        },
    );
    let s = Arc::clone(status);
    metrics.register_counter(
        "managed_reconnects_total",
        "Connection attempts after the first.",
        move || s.reconnects.load(Ordering::Relaxed) as f64,
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_stale",
        "1 while the set's staleness limit has passed since the last control-plane message.",
        move || f64::from(u8::from(s.staleness().is_some_and(|st| st.is_stale()))),
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_last_contact_age_seconds",
        "Seconds since the last control-plane message, or since the contact restored from the disk cache (NaN with neither).",
        move || {
            s.staleness()
                .and_then(|st| st.age_ms())
                .map_or(f64::NAN, |ms| ms as f64 / 1000.0)
        },
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_max_stale_seconds",
        "Staleness limit of the serving revision (0: none).",
        move || s.staleness().map_or(0.0, |st| st.limit_seconds() as f64),
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_serving_from_cache",
        "1 while the revision applied from the disk cache is not yet confirmed by the control plane.",
        move || f64::from(u8::from(s.serving_from_cache())),
    );
    let s = Arc::clone(status);
    metrics.register_labelled_counter(
        "managed_cache_writes_total",
        "Writes of the snapshot cache file, by result.",
        "result",
        move || {
            vec![
                (
                    "ok".into(),
                    s.cache_writes_ok.load(Ordering::Relaxed) as f64,
                ),
                (
                    "error".into(),
                    s.cache_writes_error.load(Ordering::Relaxed) as f64,
                ),
            ]
        },
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_identity_not_after_seconds",
        "Expiry of the node certificate, in Unix seconds.",
        move || s.identity_not_after_ms() as f64 / 1000.0,
    );
}

/// Compiles snapshot bytes like a configuration file, then confines the
/// node-local paths it names to `files.allowed_roots` (C3 spec §10.8). The
/// bootstrap owns the admin socket and metrics address: different snapshot
/// values are ignored, with one `managed_field_ignored` warning each (C2
/// spec §3.5).
fn load_snapshot(bootstrap: &Bootstrap, bytes: &[u8]) -> Result<Loaded, Vec<Problem>> {
    let context = match bootstrap.source {
        SourceKind::ControlPlane => CompileContext::managed(),
        SourceKind::Kubernetes => CompileContext::kubernetes(),
    };
    let (config, sha256) =
        config_file::compile_bytes_in(bytes, &context).map_err(|error| error.problems)?;
    // First, cached or later: every snapshot comes through here, so the plugin
    // server sockets are confined for all of them (C4 spec §12, D9).
    let refused =
        PathPolicy::for_bootstrap(bootstrap).check_all(&snapshot_paths(bootstrap, &config));
    if !refused.is_empty() {
        return Err(refused);
    }
    for pointer in ignored_fields(&config, &bootstrap.admin_socket, bootstrap.metrics_address) {
        emit(
            Level::Warn,
            "managed_field_ignored",
            json!({ "pointer": pointer }),
        );
    }
    Ok(Loaded { config, sha256 })
}

/// The node-local paths a snapshot names, absolute, with their pointers:
/// `plugin_root` resolves against the bootstrap directory (as the runtime
/// resolves it in managed mode), TLS files against the working directory
/// (as `listener_tls` and the upstream CA bundle open them; so does the CA
/// bundle of an introspection policy), and a plugin server's `socket_path` is
/// absolute by schema, so it is taken as written.
fn snapshot_paths(bootstrap: &Bootstrap, config: &CompiledConfig) -> Vec<(String, PathBuf)> {
    let spec = &config.native.spec;
    let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("/"));
    let mut paths = Vec::new();
    if let Some(root) = &spec.plugin_root {
        paths.push((
            "/spec/plugin_root".to_string(),
            bootstrap.directory().join(root),
        ));
    }
    for (i, listener) in spec.listeners.iter().enumerate() {
        if let Some(gateway_config::TlsSource::Files {
            certificate,
            private_key,
        }) = listener.tls.as_ref().and_then(|tls| tls.source())
        {
            paths.push((
                format!("/spec/listeners/{i}/tls/certificate_file"),
                cwd.join(certificate),
            ));
            paths.push((
                format!("/spec/listeners/{i}/tls/private_key_file"),
                cwd.join(private_key),
            ));
        }
        // The client CA bundle of a listener is a file the node reads at every
        // reload, so it is confined like the certificate files.
        if let Some(ca_file) = listener
            .client_auth
            .as_ref()
            .and_then(|auth| auth.ca_file.as_deref())
        {
            paths.push((
                format!("/spec/listeners/{i}/client_auth/ca_file"),
                cwd.join(ca_file),
            ));
        }
    }
    for (i, backend) in spec.backends.iter().enumerate() {
        if let Some(ca_file) = &backend.tls.ca_file {
            paths.push((format!("/spec/backends/{i}/tls/ca_file"), cwd.join(ca_file)));
        }
    }
    for (i, server) in spec.plugin_servers.iter().enumerate() {
        paths.push((
            format!("/spec/plugin_servers/{i}/socket_path"),
            PathBuf::from(&server.socket_path),
        ));
    }
    // The CA bundle an introspection endpoint is verified against is read at
    // every reload, so it is confined like the other CA files.
    for (i, policy) in spec.policies.iter().enumerate() {
        if let gateway_config::Policy::Introspection(introspection) = policy
            && let Some(ca_file) = &introspection.ca_file
        {
            paths.push((format!("/spec/policies/{i}/ca_file"), cwd.join(ca_file)));
        }
    }
    paths
}

/// The snapshot fields the bootstrap owns whose values differ from it.
fn ignored_fields(
    config: &CompiledConfig,
    admin_socket: &Path,
    metrics: SocketAddr,
) -> Vec<&'static str> {
    let spec = &config.native.spec;
    let mut ignored = Vec::new();
    if Path::new(&spec.admin.socket_path) != admin_socket {
        ignored.push("/spec/admin/socket_path");
    }
    if spec.telemetry.metrics_address.parse::<SocketAddr>().ok() != Some(metrics) {
        ignored.push("/spec/telemetry/metrics_address");
    }
    ignored
}

fn rejected(problems: Vec<Problem>) -> ApplyOutcome {
    ApplyOutcome::Rejected(
        problems
            .into_iter()
            .map(|p| ApplyFailure::new(p.code, p.pointer, p.message))
            .collect(),
    )
}

fn single(code: &str, message: &str) -> ApplyOutcome {
    ApplyOutcome::Rejected(vec![ApplyFailure::new(code, "", message)])
}

/// The reload outcome as an ACK or NACK (spec §3.4).
fn outcome(reload: ReloadOutcome) -> ApplyOutcome {
    match reload {
        ReloadOutcome::Applied { warnings, .. } => {
            for warning in warnings
                .iter()
                .filter(|w| w.code == TLS_KEY_FILE_IN_MANAGED_MODE)
            {
                emit(
                    Level::Warn,
                    "config_warning",
                    json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
                );
            }
            ApplyOutcome::Applied
        }
        ReloadOutcome::Invalid(problems) | ReloadOutcome::RestartRequired(problems) => {
            rejected(problems)
        }
        ReloadOutcome::Timeout => single(
            "PREPARE_TIMEOUT",
            "preparing the configuration took too long",
        ),
        ReloadOutcome::Busy => single("RELOAD_BUSY", "an earlier prepare has not finished"),
        ReloadOutcome::ShuttingDown => single("SHUTTING_DOWN", "the gateway is shutting down"),
        // Temporary like RELOAD_BUSY: the distributor retries it (D3).
        // Not reached today: the first apply's ACK waits for readiness, and
        // the apply thread takes one snapshot at a time.
        ReloadOutcome::NotReady => single("NOT_READY", "the gateway is not ready yet"),
        ReloadOutcome::Internal => single("INTERNAL", "the apply failed unexpectedly"),
    }
}

/// Handed from the `managed-apply` thread to the main thread.
struct FirstSnapshot {
    first: FirstGeneration,
    sha256: String,
    level: Level,
    /// Ids, versions and digests of the first bundle (no values), for the
    /// reloader's `changed` field.
    secrets: SecretsFingerprint,
    /// Fired by the readiness thread once every listener accepts.
    acked: mpsc::Sender<()>,
}

/// Compiles snapshot bytes (`load_snapshot`; a stand-in in tests).
type Load = fn(&Bootstrap, &[u8]) -> Result<Loaded, Vec<Problem>>;

/// The thread that prepares a first snapshot (C3 spec §10.5).
pub(crate) const FIRST_PREPARE_THREAD: &str = "first-prepare";

/// The temporary NACK of a configuration whose key sets have not arrived.
/// It carries no id: the distributor knows which sets it owes the node.
const CREDENTIALS_PENDING: &str = "CREDENTIALS_PENDING";

struct ManagedApply {
    bootstrap: Bootstrap,
    load: Load,
    reloader: OnceLock<Arc<Reloader>>,
    first: Mutex<Option<mpsc::Sender<FirstSnapshot>>>,
    /// V6's 30 s; shorter in tests.
    prepare_timeout: Duration,
    /// A first prepare that outlived its deadline, left to finish: while it
    /// runs, another first snapshot answers `RELOAD_BUSY` instead of racing
    /// it for the probe sockets.
    stuck: Mutex<Option<std::thread::JoinHandle<()>>>,
    /// Digests of the `(id, version)` pairs this process applied: the control
    /// plane never changes the content of a pair, so another digest for a
    /// known pair is a replayed or forged bundle.
    pins: Mutex<HeldPins>,
}

impl Apply for ManagedApply {
    fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
        self.apply_checked(snapshot, true)
    }

    /// The cache's snapshot is applied without waiting for key sets: they
    /// reach this node only from the control plane, so a restart while the
    /// control plane is away must still serve (a route that needs a key set
    /// the node does not hold answers 503 `credentials_unavailable`).
    fn apply_cached(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
        self.apply_checked(snapshot, false)
    }
}

impl ManagedApply {
    fn apply_checked(&self, snapshot: &VerifiedSnapshot, wait_for_key_sets: bool) -> ApplyOutcome {
        if let Some(failure) = self
            .pins
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .check(&snapshot.secrets)
        {
            return ApplyOutcome::Rejected(vec![failure]);
        }
        // A key set this configuration declares and the node does not hold
        // yet: temporary, the distributor sends it and offers this again.
        if wait_for_key_sets
            && !gateway_distribution::credentials::pending_process_sets(&snapshot.payload)
                .is_empty()
        {
            return single(
                CREDENTIALS_PENDING,
                "a declared key set has not arrived on this node yet",
            );
        }
        let result = match self.reloader.get() {
            Some(reloader) => outcome(reloader.apply_snapshot(
                Trigger::Managed,
                &snapshot.payload,
                &snapshot.secrets,
            )),
            None => self.apply_first(snapshot),
        };
        self.settle(result, &snapshot.secrets)
    }

    /// Remembers the pins of `bundle` once it was applied; a refused bundle
    /// never served, so it is not remembered. Returns `result` unchanged.
    fn settle(&self, result: ApplyOutcome, bundle: &SecretBundle) -> ApplyOutcome {
        if matches!(result, ApplyOutcome::Applied) {
            self.pins
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .record(bundle);
        }
        result
    }

    fn new(bootstrap: Bootstrap, load: Load, first: mpsc::Sender<FirstSnapshot>) -> Self {
        Self {
            bootstrap,
            load,
            reloader: OnceLock::new(),
            first: Mutex::new(Some(first)),
            prepare_timeout: PREPARE_TIMEOUT,
            stuck: Mutex::new(None),
            pins: Mutex::new(HeldPins::default()),
        }
    }

    /// The standalone startup steps (spec §3.3 step 5). Any failure is a NACK
    /// and the node keeps waiting; it never exits for a bad first snapshot,
    /// not even when preparing it panics.
    fn apply_first(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
        let (first, sha256, level) = match self.prepare_within(snapshot) {
            Ok(prepared) => prepared,
            Err(outcome) => return outcome,
        };
        let Some(sender) = self.first.lock().unwrap_or_else(|e| e.into_inner()).take() else {
            return single("INTERNAL", "the first snapshot was already handed over");
        };
        let (acked, ready) = mpsc::channel();
        let handed = FirstSnapshot {
            first,
            sha256,
            level,
            secrets: secrets_fingerprint(&snapshot.secrets),
            acked,
        };
        if sender.send(handed).is_err() {
            return single("SHUTTING_DOWN", "the gateway is shutting down");
        }
        // No timeout here: the readiness thread exits the process with
        // LISTENER_UNAVAILABLE (and no ACK) if the listeners never accept.
        match ready.recv() {
            Ok(()) => ApplyOutcome::Applied,
            Err(_) => single("SHUTTING_DOWN", "the gateway is shutting down"),
        }
    }

    /// `prepare_first` on the `first-prepare` thread with V6's deadline (C3
    /// spec §10.5). On timeout the thread is left to finish and the snapshot
    /// is NACKed `PREPARE_TIMEOUT` (temporary: the distributor retries it).
    fn prepare_within(
        &self,
        snapshot: &VerifiedSnapshot,
    ) -> Result<(FirstGeneration, String, Level), ApplyOutcome> {
        let mut stuck = self.stuck.lock().unwrap_or_else(|e| e.into_inner());
        if stuck.as_ref().is_some_and(|thread| !thread.is_finished()) {
            return Err(single("RELOAD_BUSY", "an earlier prepare has not finished"));
        }
        *stuck = None;
        let (tx, rx) = mpsc::channel();
        let (bootstrap, load, snapshot) = (self.bootstrap.clone(), self.load, snapshot.clone());
        let thread = std::thread::Builder::new()
            .name(FIRST_PREPARE_THREAD.into())
            .spawn(move || {
                // A late result is dropped with its probe sockets.
                let _ = tx.send(serve::contained(|| {
                    prepare_first(&bootstrap, load, &snapshot)
                }));
            })
            .map_err(|_| single("INTERNAL", "cannot start the prepare thread"))?;
        match rx.recv_timeout(self.prepare_timeout) {
            Ok(Ok(prepared)) => prepared,
            // The hook logged it; the probes and plugins dropped on unwind.
            Ok(Err(_)) | Err(RecvTimeoutError::Disconnected) => {
                Err(single("INTERNAL", "the apply failed unexpectedly"))
            }
            Err(RecvTimeoutError::Timeout) => {
                *stuck = Some(thread);
                Err(single(
                    "PREPARE_TIMEOUT",
                    "preparing the configuration took too long",
                ))
            }
        }
    }
}

/// Compile, checks and `serve::prepare_first`: the part that runs
/// control-plane input, with panics contained by the caller.
fn prepare_first(
    bootstrap: &Bootstrap,
    load: Load,
    snapshot: &VerifiedSnapshot,
) -> Result<(FirstGeneration, String, Level), ApplyOutcome> {
    let loaded = load(bootstrap, &snapshot.payload).map_err(rejected)?;
    let unavailable = unavailable_capabilities_in(&loaded.config, Mode::Managed);
    if !unavailable.is_empty() {
        return Err(rejected(unavailable));
    }
    // The snapshot's metrics address is ignored, so is its warning.
    for warning in startup_warnings(&loaded.config)
        .into_iter()
        .filter(|w| w.code != METRICS_EXPOSED)
    {
        emit(
            Level::Warn,
            "config_warning",
            json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
        );
    }
    let mut managed_notes = managed_warnings(&loaded.config);
    managed_notes.extend(credential_cache_warnings(
        &loaded.config,
        bootstrap.cache.enabled,
    ));
    let level = loaded.config.native.spec.telemetry.log_level.into();
    let first = serve::prepare_first(loaded.config, bootstrap.directory(), &snapshot.secrets)
        .map_err(|problem| rejected(vec![problem]))?;
    // After the prepare succeeded: a snapshot that is refused warns of nothing.
    for warning in managed_notes {
        emit(
            Level::Warn,
            "config_warning",
            json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
        );
    }
    Ok((first, loaded.sha256, level))
}

/// SIGTERM and SIGINT raise `stop`, from startup on. While waiting for the
/// first snapshot the main thread polls it; once Pingora runs, its own
/// handler shuts down, and `stop` covers only the hand-over, before that
/// handler is registered (`NoUpgradeShutdown::early_stop`).
fn install_stop_signals(stop: Arc<AtomicBool>) -> std::io::Result<()> {
    let (registered_tx, registered_rx) = mpsc::sync_channel(1);
    std::thread::Builder::new()
        .name("managed-signals".into())
        .spawn(move || {
            let runtime = match tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
            {
                Ok(runtime) => runtime,
                Err(error) => {
                    let _ = registered_tx.send(Err(error));
                    return;
                }
            };
            runtime.block_on(async move {
                let (mut term, mut int) = match (
                    signal(SignalKind::terminate()),
                    signal(SignalKind::interrupt()),
                ) {
                    (Ok(term), Ok(int)) => (term, int),
                    (Err(error), _) | (_, Err(error)) => {
                        let _ = registered_tx.send(Err(error));
                        return;
                    }
                };
                let _ = registered_tx.send(Ok(()));
                loop {
                    tokio::select! {
                        _ = term.recv() => {}
                        _ = int.recv() => {}
                    }
                    stop.store(true, Ordering::SeqCst);
                }
            });
        })?;
    registered_rx
        .recv()
        .map_err(|_| std::io::Error::other("the signal thread ended early"))?
}

/// Step 4: the first snapshot, or `None` once SIGTERM/SIGINT raised
/// `stop`. A stop that raced the hand-over wins: dropping the handed
/// snapshot closes its `acked` channel, so it is NACKed `SHUTTING_DOWN`,
/// and its probe sockets are released.
fn wait_for_first(
    first: &mpsc::Receiver<FirstSnapshot>,
    stop: &AtomicBool,
) -> Option<FirstSnapshot> {
    loop {
        match first.recv_timeout(WAIT_TICK) {
            Ok(handed) if !stop.load(Ordering::SeqCst) => return Some(handed),
            Err(RecvTimeoutError::Timeout) if !stop.load(Ordering::SeqCst) => {}
            _ => return None,
        }
    }
}

fn signal_unavailable(output: Output, message: &str) -> u8 {
    output::problems(output, &[Problem::new(SIGNAL_UNAVAILABLE, "", message)]);
    exit::IO
}

pub fn run(args: &ServeArgs, path: &Path) -> u8 {
    if !harden::process() {
        warn_line("harden_failed", json!({}));
    }
    // 1. Signal handlers before anything slow, then bootstrap and identity.
    let sighup = match sighup::install() {
        Ok(slot) => slot,
        Err(_) => return signal_unavailable(args.output, "cannot install the SIGHUP handler"),
    };
    let stop = Arc::new(AtomicBool::new(false));
    if install_stop_signals(Arc::clone(&stop)).is_err() {
        return signal_unavailable(args.output, "cannot install the SIGTERM handler");
    }
    let (bootstrap, identity) = match load_all(path, args.output) {
        Ok(loaded) => loaded,
        Err(code) => return code,
    };
    if !identity.valid_at(now_ms() as i64) {
        warn_line("identity_expired", json!({ "serial": identity.serial }));
    }
    if !bootstrap.metrics_address.ip().to_canonical().is_loopback() {
        warn_line(
            "config_warning",
            json!({ "code": METRICS_EXPOSED, "pointer": BOOTSTRAP_METRICS_POINTER,
                    "message": "the metrics endpoint is reachable from other hosts and has no authentication" }),
        );
    }
    // The cache directory is checked (and created) before anything binds.
    let cache = match open_cache(&bootstrap, &identity.node_id) {
        Ok(cache) => cache,
        Err(problem) => return serve::fail(args.output, problem),
    };
    // A panic before the first generation serves is fatal, as in standalone,
    // except while the `managed-apply` thread prepares a first snapshot:
    // that panic is contained and NACKed `INTERNAL` (`serve::contained`).
    serve::install_panic_hook();

    // 2. Admin socket and metrics from the bootstrap; log level `info`.
    let admin_socket = match serve::start_admin(&bootstrap.admin_socket) {
        Ok(socket) => socket,
        // `admin::bind` names the native field; here the bootstrap owns it.
        Err(problem) => {
            return serve::fail(
                args.output,
                Problem {
                    pointer: BOOTSTRAP_ADMIN_POINTER.into(),
                    ..problem
                },
            );
        }
    };
    let log = AccessLog::start(ACCESS_LOG_CAPACITY);
    let (telemetry, metrics_address) = match serve::start_telemetry(
        &bootstrap.metrics_address.to_string(),
        Level::Info,
        BOOTSTRAP_METRICS_POINTER,
        &log,
    ) {
        Ok(started) => started,
        Err(problem) => return serve::fail(args.output, problem),
    };
    let status = Arc::new(ManagedStatus::new(&identity.node_id, &bootstrap.endpoint));
    status.set_identity(
        &identity.serial,
        identity.not_after_ms,
        identity.loaded_at_ms,
    );
    // The staleness deadline closes the process-wide serve gate (C3 §10.6).
    let staleness = Arc::new(Staleness::new(
        SystemClock::shared(),
        Box::new(|at| serve_gate().set_deadline(at)),
    ));
    status.configure(
        Settings {
            cache_enabled: bootstrap.cache.enabled,
            cache_directory: bootstrap.cache.directory.display().to_string(),
            wait_seconds: bootstrap.cache.startup_wait.as_secs(),
            health_address: bootstrap.health_address.map(|a| a.to_string()),
        },
        Arc::clone(&staleness),
    );
    status.set_source_kind(bootstrap.source);
    register_metrics(telemetry.metrics(), &status);
    let admin = Arc::new(admin::AdminState::new(
        capability_names(),
        Some(Arc::clone(&status)),
    ));
    let _admin_server = match admin::serve(admin_socket, Arc::clone(&admin)) {
        Ok(server) => server,
        Err(e) => {
            return serve::fail(
                args.output,
                Problem::new(
                    admin::ADMIN_UNAVAILABLE,
                    BOOTSTRAP_ADMIN_POINTER,
                    format!("cannot start the admin server: {}", e.kind()),
                ),
            );
        }
    };

    // The readiness endpoint, bound with the admin socket and metrics, so a
    // load balancer sees 503 before the first snapshot (C3 spec §10.7).
    let _health = match bootstrap.health_address {
        Some(address) => match start_health(address, Arc::clone(&admin)) {
            Ok(server) => {
                emit(
                    Level::Info,
                    "health_listening",
                    json!({ "address": server.address().to_string() }),
                );
                Some(server)
            }
            Err(problem) => {
                output::problems(args.output, &[problem]);
                return exit::IO;
            }
        },
        None => None,
    };
    let startup = load_startup(
        cache.as_deref(),
        &status,
        &staleness,
        bootstrap.cache.startup_wait,
    );
    let monitor = match Monitor::spawn(
        Arc::clone(&staleness),
        persist_contact(cache.clone(), Arc::clone(&status), events()),
        events(),
        MONITOR_TICK,
    ) {
        Ok(monitor) => monitor,
        Err(_) => return signal_unavailable(args.output, "cannot start the contact monitor"),
    };

    // 3. The distribution client, then READY=1: "started" means the process
    // and the admin socket are up; traffic readiness is /health/ready.
    let (first_tx, first_rx) = mpsc::channel::<FirstSnapshot>();
    let apply = Arc::new(ManagedApply::new(
        bootstrap.clone(),
        load_snapshot,
        first_tx,
    ));
    emit_lifecycle(
        "managed_started",
        json!({
            "node_id": identity.node_id,
            "endpoint": bootstrap.endpoint,
            "metrics_address": metrics_address.to_string(),
        }),
    );
    let config = ClientConfig {
        bootstrap: bootstrap.clone(),
        identity,
        runtime_version: env!("CARGO_PKG_VERSION").to_string(),
        capabilities: capabilities(),
        staleness,
        cache,
        startup,
    };
    let client: Arc<ClientHandle> = match client::spawn(
        config,
        Arc::clone(&apply) as Arc<dyn Apply>,
        events(),
        Arc::clone(&status),
    ) {
        Ok(client) => Arc::new(client),
        Err(_) => return signal_unavailable(args.output, "cannot start the distribution client"),
    };
    let on_hangup = Arc::clone(&client);
    sighup.attach_managed(Box::new(move || {
        emit(
            Level::Info,
            "managed_reconnect",
            json!({ "trigger": "sighup" }),
        );
        on_hangup.reconnect_now();
    }));
    serve::notify_systemd();

    // 4. Wait for the first snapshot, or for SIGTERM/SIGINT.
    let Some(handed) = wait_for_first(&first_rx, &stop) else {
        admin.shutting_down.store(true, Ordering::SeqCst);
        let _ = client.shutdown(STOP_WITHIN);
        monitor.shutdown();
        // `_admin_server` drops here and unlinks the socket.
        return exit::OK;
    };

    // 6. Serve it; the ACK goes out from the readiness thread. The metrics
    // registry predates the snapshot, so its backends are published now (E3).
    set_level(handed.level);
    telemetry
        .metrics()
        .backends_published(handed.first.backend_ids());
    let acked = handed.acked;
    let reload_bootstrap = bootstrap.clone();
    let first_secrets = handed.secrets;
    let apply_slot = Arc::clone(&apply);
    let code = serve::serve_generation(
        handed.first,
        GenerationRun {
            output: args.output,
            sha256: handed.sha256,
            reload_path: bootstrap.path.clone(),
            reloader: Box::new(move |parts| {
                Reloader::new_managed(
                    parts,
                    Box::new(move |bytes: &[u8]| load_snapshot(&reload_bootstrap, bytes)),
                )
                .with_first_secrets(first_secrets)
            }),
            telemetry,
            metrics_address,
            log,
            admin,
            admin_socket: None,
            on_reloader: Box::new(move |reloader| {
                let _ = apply_slot.reloader.set(reloader);
            }),
            on_ready: Box::new(move || {
                let _ = acked.send(());
            }),
            early_stop: Some(stop),
        },
    );
    let _ = client.shutdown(STOP_WITHIN);
    monitor.shutdown();
    code
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_distribution::bootstrap::parse;
    use serde_json::Value;
    use std::path::PathBuf;
    use std::time::Instant;

    fn bootstrap_document() -> serde_json::Value {
        json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://127.0.0.1:8471" },
            "identity": {
                "certificate_file": "/etc/gateway/node.crt",
                "private_key_file": "/etc/gateway/node.key",
                "ca_file": "/etc/gateway/ca.pem"
            },
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090" }
        })
    }

    fn parse_bootstrap(doc: serde_json::Value) -> Bootstrap {
        parse(
            &serde_json::to_vec(&doc).unwrap(),
            PathBuf::from("/etc/gateway/b.json"),
        )
        .unwrap()
    }

    /// The default bootstrap: no `files`, so the only root is its directory, `/etc/gateway`.
    fn bootstrap() -> Bootstrap {
        parse_bootstrap(bootstrap_document())
    }

    /// The same bootstrap with `files.allowed_roots` written out. `parse` does not
    /// look at the disk, so the roots need not exist.
    fn bootstrap_with_roots(roots: &[&str]) -> Bootstrap {
        let mut doc = bootstrap_document();
        doc["files"] = json!({ "allowed_roots": roots });
        parse_bootstrap(doc)
    }

    #[test]
    fn reload_outcomes_map_to_the_spec_codes() {
        assert_eq!(
            outcome(ReloadOutcome::Applied {
                generation: 2,
                previous: 1,
                changed: true,
                warnings: vec![],
            }),
            ApplyOutcome::Applied
        );
        let restart = outcome(ReloadOutcome::RestartRequired(vec![Problem::new(
            gateway_runtime::RESTART_REQUIRED,
            "/spec/listeners/0/address",
            "changing a listener address requires a restart",
        )]));
        let ApplyOutcome::Rejected(errors) = restart else {
            panic!()
        };
        assert_eq!(
            (errors[0].code.as_str(), errors[0].pointer.as_str()),
            ("RESTART_REQUIRED", "/spec/listeners/0/address")
        );
        let code = |o: ReloadOutcome| match outcome(o) {
            ApplyOutcome::Rejected(e) => e[0].code.clone(),
            ApplyOutcome::Applied => "ACK".into(),
        };
        assert_eq!(code(ReloadOutcome::Timeout), "PREPARE_TIMEOUT");
        assert_eq!(code(ReloadOutcome::Busy), "RELOAD_BUSY");
        assert_eq!(code(ReloadOutcome::ShuttingDown), "SHUTTING_DOWN");
        assert_eq!(code(ReloadOutcome::Internal), "INTERNAL");
        assert_eq!(code(ReloadOutcome::NotReady), "NOT_READY");
        let ApplyOutcome::Rejected(errors) = outcome(ReloadOutcome::NotReady) else {
            panic!()
        };
        assert_eq!(
            (errors[0].pointer.as_str(), errors[0].message.as_str()),
            ("", "the gateway is not ready yet")
        );
    }

    #[test]
    fn snapshots_compile_like_files_and_keep_the_digest() {
        let bytes = include_bytes!("../../../examples/standalone/gateway-minimal.json");
        let loaded = load_snapshot(&bootstrap(), bytes).unwrap();
        assert_eq!(loaded.config.listeners.len(), 1);
        assert_eq!(loaded.sha256.len(), 64);
        assert!(load_snapshot(&bootstrap(), b"{ nope").is_err());
    }

    #[test]
    fn a_configuration_whose_key_set_has_not_arrived_is_nacked_as_temporary() {
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let payload =
            br#"{"spec": {"credential_sets": [{"id": "never-sent", "kind": "api_key"}]}}"#;
        let ApplyOutcome::Rejected(errors) = apply.apply(&verified(payload)) else {
            panic!("a pending key set must be refused");
        };
        assert_eq!(errors.len(), 1);
        assert_eq!(errors[0].code, CREDENTIALS_PENDING);
        assert!(client::TEMPORARY.contains(&CREDENTIALS_PENDING));
        assert!(rx.try_recv().is_err(), "nothing was handed over");
        assert!(
            apply.first.lock().unwrap().is_some(),
            "still waiting for a first snapshot"
        );
    }

    #[test]
    fn a_snapshot_from_the_cache_does_not_wait_for_its_key_sets() {
        let (tx, _rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let payload =
            br#"{"spec": {"credential_sets": [{"id": "never-sent", "kind": "api_key"}]}}"#;
        // The payload is not a servable configuration, so the cache apply
        // fails; what matters is that it did not stop at the key set.
        let ApplyOutcome::Rejected(errors) = apply.apply_cached(&verified(payload)) else {
            panic!("this payload cannot compile");
        };
        assert_ne!(errors[0].code, CREDENTIALS_PENDING);
    }

    #[test]
    fn a_managed_node_lists_each_capability_once_and_every_managed_only_name() {
        let mut names = capability_names();
        for name in [
            "secret_bundle",
            "kubernetes_source",
            "credential_sets",
            "api_key",
            "client_cert_sets",
            "introspection",
            "jwt_profile",
        ] {
            assert!(names.contains(&name), "{name}");
        }
        let listed = names.len();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), listed, "a capability is listed twice");
    }

    #[test]
    fn only_a_kubernetes_node_compiles_an_empty_route_table() {
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ))
        .unwrap();
        doc["spec"]["backends"] = json!([]);
        doc["spec"]["routes"] = json!([]);
        let bytes = serde_json::to_vec(&doc).unwrap();
        assert!(load_snapshot(&bootstrap(), &bytes).is_err());
        let mut kubernetes = bootstrap_document();
        kubernetes["source"] = json!("kubernetes");
        let loaded = load_snapshot(&parse_bootstrap(kubernetes), &bytes).unwrap();
        assert!(loaded.config.routes.is_empty());
    }

    #[test]
    fn a_first_snapshot_that_cannot_compile_is_nacked_and_keeps_waiting() {
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let snapshot = verified(b"{\"apiVersion\": 1}");
        assert!(matches!(apply.apply(&snapshot), ApplyOutcome::Rejected(_)));
        assert!(rx.try_recv().is_err());
        assert!(
            apply.first.lock().unwrap().is_some(),
            "still waiting for a first snapshot"
        );
    }

    fn https_refs_document() -> Vec<u8> {
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ))
        .unwrap();
        doc["spec"]["listeners"][0]["protocol"] = serde_json::json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] =
            serde_json::json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
        doc.to_string().into_bytes()
    }

    fn entry(id: &str, version: &str, digest: u8) -> gateway_config::SecretEntry {
        gateway_config::SecretEntry {
            id: id.into(),
            version: version.into(),
            media_type: "application/x-pem-file".into(),
            sha256: [digest; 32],
            value: gateway_config::Secret::new(b"fake".to_vec()),
        }
    }

    #[test]
    fn a_first_snapshot_whose_references_are_not_in_the_bundle_is_nacked_and_keeps_waiting() {
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let ApplyOutcome::Rejected(errors) = apply.apply(&verified(&https_refs_document())) else {
            panic!("a missing secret must be refused")
        };
        let seen: Vec<(&str, &str)> = errors
            .iter()
            .map(|e| (e.code.as_str(), e.pointer.as_str()))
            .collect();
        assert_eq!(
            seen[0],
            ("SECRET_MISSING", "/spec/listeners/0/tls/certificate_ref")
        );
        assert!(rx.try_recv().is_err());
        assert!(
            apply.first.lock().unwrap().is_some(),
            "still waiting for a first snapshot"
        );
    }

    #[test]
    fn a_bundle_nothing_references_is_nacked() {
        let (tx, _rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let mut snapshot = verified(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ));
        snapshot.secrets = Arc::new(
            gateway_config::SecretBundle::from_entries(vec![entry("stray", "1", 0)]).unwrap(),
        );
        let ApplyOutcome::Rejected(errors) = apply.apply(&snapshot) else {
            panic!("must be refused")
        };
        assert_eq!(
            (errors[0].code.as_str(), errors[0].pointer.as_str()),
            ("SECRET_UNREFERENCED", "/secrets/stray")
        );
    }

    #[test]
    fn the_first_snapshots_bundle_reaches_the_prepare() {
        // Both references are in the bundle, so the refusal comes from reading
        // the (not a PEM) values, which shows the bundle was passed on.
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let mut snapshot = verified(&https_refs_document());
        snapshot.secrets = Arc::new(
            gateway_config::SecretBundle::from_entries(vec![
                entry("edge-cert", "1", 1),
                entry("edge-key", "1", 2),
            ])
            .unwrap(),
        );
        let ApplyOutcome::Rejected(errors) = apply.apply(&snapshot) else {
            panic!("a value that is not a certificate must be refused")
        };
        assert!(
            errors
                .iter()
                .all(|e| e.code != "SECRET_MISSING" && e.code != "SECRET_UNREFERENCED"),
            "{errors:?}"
        );
        assert!(errors[0].pointer.starts_with("/spec/listeners/0/tls/"));
        assert!(!format!("{errors:?}").contains("fake"));
        assert!(rx.try_recv().is_err());
        let other =
            gateway_config::SecretBundle::from_entries(vec![entry("edge-cert", "1", 7)]).unwrap();
        assert!(
            apply.pins.lock().unwrap().check(&other).is_none(),
            "a refused bundle is not remembered"
        );
    }

    /// A certificate and key for `edge.test`, generated here, valid for a day.
    fn pem_pair() -> (Vec<u8>, Vec<u8>) {
        use openssl::asn1::Asn1Time;
        use openssl::ec::{EcGroup, EcKey};
        use openssl::hash::MessageDigest;
        use openssl::nid::Nid;
        use openssl::pkey::PKey;
        use openssl::x509::{X509, X509NameBuilder};
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
        let mut name = X509NameBuilder::new().unwrap();
        name.append_entry_by_text("CN", "edge.test").unwrap();
        let name = name.build();
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name).unwrap();
        builder.set_issuer_name(&name).unwrap();
        builder.set_pubkey(&key).unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(1).unwrap())
            .unwrap();
        builder.sign(&key, MessageDigest::sha256()).unwrap();
        (
            builder.build().to_pem().unwrap(),
            key.private_key_to_pem_pkcs8().unwrap(),
        )
    }

    #[test]
    fn a_first_snapshot_that_fails_after_its_certificates_loaded_leaves_no_cell_behind() {
        // The Lua demo with a plugin root that does not exist next to this
        // bootstrap: the prepare fails after the listener's certificate was
        // read, and before any socket is bound.
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-lua.json"
        ))
        .unwrap();
        let id = "first-fails-after-tls";
        doc["spec"]["plugin_root"] = serde_json::json!("plugins");
        doc["spec"]["listeners"][0]["id"] = serde_json::json!(id);
        doc["spec"]["listeners"][0]["protocol"] = serde_json::json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] =
            serde_json::json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
        for route in doc["spec"]["routes"].as_array_mut().unwrap() {
            route["listener_id"] = serde_json::json!(id);
        }
        let (cert, key) = pem_pair();
        let entry = |id: &str, pem: Vec<u8>| gateway_config::SecretEntry {
            id: id.into(),
            version: "1".into(),
            media_type: "application/x-pem-file".into(),
            sha256: openssl::sha::sha256(&pem),
            value: gateway_config::Secret::new(pem),
        };
        let mut snapshot = verified(doc.to_string().as_bytes());
        snapshot.secrets = Arc::new(
            gateway_config::SecretBundle::from_entries(vec![
                entry("edge-cert", cert),
                entry("edge-key", key),
            ])
            .unwrap(),
        );
        let (tx, _rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let ApplyOutcome::Rejected(errors) = apply.apply(&snapshot) else {
            panic!("the plugin root does not exist")
        };
        assert_eq!(
            errors.iter().map(|e| e.code.as_str()).collect::<Vec<_>>(),
            ["PLUGIN_UNAVAILABLE"],
            "the certificates loaded, so the refusal comes from the plugin root"
        );
        assert!(
            gateway_runtime::listener_certs().current(id).is_none(),
            "a refused first snapshot must not leave its key in the registry"
        );
    }

    fn one_entry(digest: u8) -> SecretBundle {
        SecretBundle::from_entries(vec![entry("edge-cert", "1", digest)]).unwrap()
    }

    #[test]
    fn an_applied_bundle_is_remembered_and_its_pair_cannot_come_back_with_other_content() {
        let (tx, _rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        // Nothing served yet: the same pair with another digest is not reuse.
        assert!(apply.pins.lock().unwrap().check(&one_entry(9)).is_none());
        assert_eq!(
            apply.settle(ApplyOutcome::Applied, &one_entry(1)),
            ApplyOutcome::Applied
        );
        // The same snapshot again is fine; other content for the pair is not.
        let mut same = verified(b"{}");
        same.secrets = Arc::new(one_entry(1));
        assert!(apply.pins.lock().unwrap().check(&same.secrets).is_none());
        let mut other = verified(b"{}");
        other.secrets = Arc::new(one_entry(9));
        let ApplyOutcome::Rejected(errors) = apply.apply(&other) else {
            panic!("a reused pair must be refused")
        };
        assert_eq!(
            (errors[0].code.as_str(), errors[0].pointer.as_str()),
            ("SECRET_REUSED", "/secrets/edge-cert")
        );
    }

    #[test]
    fn a_refused_bundle_leaves_the_pins_as_they_were() {
        let (tx, _rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let refused = ApplyOutcome::Rejected(vec![ApplyFailure::new("X", "/y", "z")]);
        assert_eq!(apply.settle(refused.clone(), &one_entry(1)), refused);
        assert!(
            apply.pins.lock().unwrap().check(&one_entry(9)).is_none(),
            "a bundle that never served is not remembered"
        );
    }

    #[test]
    fn a_reused_secret_version_with_other_content_is_nacked_before_anything_runs() {
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        apply.pins.lock().unwrap().record(
            &gateway_config::SecretBundle::from_entries(vec![entry("edge-cert", "1", 1)]).unwrap(),
        );
        let mut snapshot = verified(&https_refs_document());
        snapshot.secrets = Arc::new(
            gateway_config::SecretBundle::from_entries(vec![
                entry("edge-cert", "1", 9),
                entry("edge-key", "1", 2),
            ])
            .unwrap(),
        );
        let ApplyOutcome::Rejected(errors) = apply.apply(&snapshot) else {
            panic!("a reused version must be refused")
        };
        assert_eq!(errors.len(), 1);
        assert_eq!(
            (errors[0].code.as_str(), errors[0].pointer.as_str()),
            ("SECRET_REUSED", "/secrets/edge-cert")
        );
        assert!(rx.try_recv().is_err());
        assert!(apply.first.lock().unwrap().is_some());
    }

    /// A minimal snapshot that names one plugin server and binds nothing to it
    /// (an unbound server is only the `NOT_ENFORCED` warning).
    fn with_plugin_socket(socket: &'static str) -> impl FnOnce(&mut serde_json::Value) {
        move |doc| {
            doc["spec"]["plugin_servers"] = json!([{ "id": "enrich", "socket_path": socket }]);
        }
    }

    fn seen(problems: &[Problem]) -> Vec<(&str, &str)> {
        problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str()))
            .collect()
    }

    #[test]
    fn a_plugin_socket_inside_an_allowed_root_is_accepted() {
        let b = bootstrap_with_roots(&["/run/gateway-plugin"]);
        let loaded = load_snapshot(
            &b,
            &minimal(with_plugin_socket("/run/gateway-plugin/enrich.sock")),
        );
        assert!(loaded.is_ok(), "{:?}", loaded.err());
    }

    #[test]
    fn a_plugin_socket_outside_the_allowed_roots_is_refused_with_its_pointer_and_without_its_path()
    {
        // The default root is /etc/gateway; the socket directory is not in it.
        let Err(problems) = load_snapshot(
            &bootstrap(),
            &minimal(with_plugin_socket("/run/gateway-plugin/enrich.sock")),
        ) else {
            panic!("a socket outside every root must be refused")
        };
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
        assert!(
            problems
                .iter()
                .all(|p| !p.message.contains("gateway-plugin")),
            "a message must not name the path: {problems:?}"
        );
    }

    #[test]
    fn a_dot_dot_path_cannot_climb_out_of_a_plugin_socket_root() {
        let b = bootstrap_with_roots(&["/run/gateway-plugin"]);
        let Err(problems) = load_snapshot(
            &b,
            &minimal(with_plugin_socket(
                "/run/gateway-plugin/../gateway/other.sock",
            )),
        ) else {
            panic!("a path that leaves the root after `..` must be refused")
        };
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
    }

    #[test]
    fn each_plugin_server_is_checked_with_its_own_index() {
        let b = bootstrap_with_roots(&["/run/gateway-plugin"]);
        let bytes = minimal(|doc| {
            doc["spec"]["plugin_servers"] = json!([
                { "id": "a", "socket_path": "/run/gateway-plugin/a.sock" },
                { "id": "b", "socket_path": "/tmp/b.sock" },
            ]);
        });
        let problems = load_snapshot(&b, &bytes).err().unwrap();
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/1/socket_path")]
        );
    }

    #[test]
    fn the_nodes_own_admin_socket_is_never_a_plugin_socket() {
        // The bootstrap owns the admin socket. A snapshot that gives its own admin
        // path a different value is ignored with a warning, so the compiler's
        // ADDRESS_CONFLICT check (plugin socket against the snapshot's admin path)
        // does not see a clash with the node's real admin socket. The path policy
        // does, even though `/run` is an allowed root here.
        let b = bootstrap_with_roots(&["/run"]);
        let bytes = minimal(|doc| {
            doc["spec"]["admin"]["socket_path"] = json!("/run/elsewhere/admin.sock");
            doc["spec"]["plugin_servers"] =
                json!([{ "id": "enrich", "socket_path": "/run/gateway/admin.sock" }]);
        });
        let problems = load_snapshot(&b, &bytes).err().unwrap();
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
    }

    #[test]
    fn an_empty_plugin_servers_list_loads_like_no_list() {
        let bootstrap = bootstrap();
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ))
        .unwrap();
        doc["spec"]["plugin_servers"] = serde_json::json!([]);
        let loaded = load_snapshot(&bootstrap, doc.to_string().as_bytes());
        assert!(loaded.is_ok(), "{:?}", loaded.err());
    }

    #[test]
    fn the_python_example_is_confined_by_the_same_load_every_snapshot_goes_through() {
        // The first snapshot, the offline cache and every later snapshot are all
        // compiled by `load_snapshot`, so one test of it covers them. The example
        // names the socket `/run/gateway-plugin/enrich.sock` and its TLS files
        // (see `gateway-python.json`); with the default root all of them are outside.
        let python = include_bytes!("../../../examples/standalone/gateway-python.json");
        let problems = load_snapshot(&bootstrap(), python).err().unwrap();
        assert!(
            problems
                .iter()
                .any(|p| p.pointer == "/spec/plugin_servers/0/socket_path"
                    && p.code == "PATH_NOT_ALLOWED"),
            "{problems:?}"
        );
    }

    #[test]
    fn the_confinement_codes_are_permanent_so_the_distributor_does_not_retry_them() {
        // `TEMPORARY` is the set the node's startup wait and the distributor retry.
        // A refusal that no retry can change must stay out of it, otherwise a
        // canary would wait for a plugin server that is not coming.
        for code in [
            "PATH_NOT_ALLOWED",
            gateway_runtime::PLUGIN_UNAVAILABLE,
            gateway_runtime::PLUGIN_INVALID,
        ] {
            assert!(
                !gateway_distribution::client::TEMPORARY.contains(&code),
                "{code} must not be a temporary NACK code"
            );
        }
    }

    #[test]
    fn a_first_snapshot_whose_plugin_socket_is_outside_the_roots_is_nacked_and_keeps_waiting() {
        let (apply, _tx, rx) = first_apply();
        let applier = apply_on_thread(
            &apply,
            minimal(with_plugin_socket("/run/gateway-plugin/enrich.sock")),
        );
        // The refusal is immediate. Wait with a limit all the same: a regression
        // fails at the assertion below instead of hanging the test run.
        let deadline = Instant::now() + Duration::from_secs(10);
        while !applier.is_finished() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            applier.is_finished(),
            "the apply did not return: the socket path was not confined"
        );
        let ApplyOutcome::Rejected(errors) = applier.join().unwrap() else {
            panic!("a socket outside the allowed roots must be NACKed")
        };
        let codes: Vec<(&str, &str)> = errors
            .iter()
            .map(|e| (e.code.as_str(), e.pointer.as_str()))
            .collect();
        assert_eq!(
            codes,
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
        assert!(
            rx.try_recv().is_err(),
            "nothing was handed over for a refused snapshot"
        );
        assert!(
            apply.first.lock().unwrap().is_some(),
            "still waiting for a first snapshot"
        );
    }

    #[test]
    fn a_first_snapshot_binding_an_unreachable_plugin_server_is_nacked_and_keeps_waiting() {
        // The socket lies inside the root, so the confinement lets it through; the
        // entry is bound and fail-closed, and nothing listens on the socket, so
        // the handshake that every managed apply runs refuses the snapshot.
        let root = std::env::temp_dir().join(format!("zaaf-managed-plugin-{}", std::process::id()));
        let socket = root.join("enrich.sock");
        let socket = socket.to_str().unwrap().to_string();
        let b = bootstrap_with_roots(&[root.to_str().unwrap()]);
        let (tx, rx) = mpsc::channel();
        let apply = Arc::new(ManagedApply::new(b, load_snapshot, tx));
        let bytes = minimal(|doc| {
            doc["spec"]["plugin_servers"] = json!([{ "id": "enrich", "socket_path": socket }]);
            doc["spec"]["plugins"] = json!([{
                "id": "p",
                "kind": "python",
                "server": "enrich",
                "plugin": "enrich",
                "config": {},
                "input_headers": [],
                "owned_headers": ["x-tier"],
                "deadline_ms": 200,
                "failure_mode": "closed",
                "allow_reject": false
            }]);
            doc["spec"]["routes"][0]["plugin_ids"] = json!(["p"]);
        });
        let applier = apply_on_thread(&apply, bytes);
        let deadline = Instant::now() + Duration::from_secs(10);
        while !applier.is_finished() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            applier.is_finished(),
            "the apply did not return: the handshake did not refuse the snapshot"
        );
        let ApplyOutcome::Rejected(errors) = applier.join().unwrap() else {
            panic!("an unreachable fail-closed plugin server must be NACKed")
        };
        let codes: Vec<(&str, &str)> = errors
            .iter()
            .map(|e| (e.code.as_str(), e.pointer.as_str()))
            .collect();
        assert_eq!(
            codes,
            [("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")]
        );
        assert!(
            errors.iter().all(|e| !e.message.contains(&socket)),
            "a message must not name the path: {errors:?}"
        );
        assert!(
            rx.try_recv().is_err(),
            "nothing was handed over for a refused snapshot"
        );
        assert!(
            apply.first.lock().unwrap().is_some(),
            "still waiting for a first snapshot"
        );
    }

    fn verified(payload: &[u8]) -> VerifiedSnapshot {
        VerifiedSnapshot {
            deployment_set_id: String::new(),
            revision: gateway_distribution::RevisionKey {
                source_id: String::new(),
                epoch: 1,
                generation: 1,
                snapshot_id: String::new(),
                payload_sha256: [0; 32],
                secrets_sha256: None,
            },
            required_capabilities: vec![],
            payload: payload.to_vec(),
            max_stale_seconds: 0,
            minimum_runtime_version: String::new(),
            secrets: std::sync::Arc::new(gateway_config::SecretBundle::empty()),
        }
    }

    const SET: &str = "6f1c1b7e-2f0a-4c55-9d43-0d1f5a3b9e21";

    /// A snapshot whose envelope verifies, requiring `capabilities`.
    fn cacheable(
        generation: u64,
        capabilities: &[&str],
        max_stale_seconds: u64,
    ) -> VerifiedSnapshot {
        let payload = b"{}".to_vec();
        VerifiedSnapshot {
            deployment_set_id: SET.into(),
            revision: gateway_distribution::RevisionKey {
                source_id: format!("control-plane:{SET}"),
                epoch: 1,
                generation,
                snapshot_id: format!("{SET}/1/{generation}"),
                payload_sha256: openssl::sha::sha256(&payload),
                secrets_sha256: None,
            },
            required_capabilities: capabilities.iter().map(|c| c.to_string()).collect(),
            payload,
            max_stale_seconds,
            minimum_runtime_version: String::new(),
            secrets: std::sync::Arc::new(gateway_config::SecretBundle::empty()),
        }
    }

    /// A private (0700) cache directory, removed on drop.
    struct CacheDir(PathBuf);

    impl CacheDir {
        fn new(label: &str) -> Self {
            use std::os::unix::fs::DirBuilderExt;
            let dir =
                std::env::temp_dir().join(format!("zaaf-managed-{label}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
            Self(dir)
        }

        fn open(&self) -> Arc<Cache> {
            Arc::new(
                Cache::open(
                    &self.0,
                    "edge-1",
                    env!("CARGO_PKG_VERSION"),
                    capabilities(),
                    SystemClock::shared(),
                    Arc::new(|_, _, _| {}),
                )
                .unwrap(),
            )
        }
    }

    impl Drop for CacheDir {
        fn drop(&mut self) {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&self.0, std::fs::Permissions::from_mode(0o700));
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn tracker() -> Staleness {
        Staleness::new(SystemClock::shared(), Box::new(|_| {}))
    }

    /// The three-valued `Persist`: nothing to write is `Skipped` (the
    /// next tick tries again), never `Failed` (which would hold the first
    /// write after serving starts off for 60 s, C3 spec §10.2).
    #[test]
    fn persist_contact_writes_only_while_serving_and_reports_what_it_did() {
        use std::os::unix::fs::PermissionsExt;
        let status = Arc::new(ManagedStatus::new("edge-1", "https://127.0.0.1:8471"));
        let seen: Arc<Mutex<Vec<(EventLevel, String, serde_json::Value)>>> =
            Arc::new(Mutex::new(Vec::new()));
        let sink: Events = {
            let seen = Arc::clone(&seen);
            Arc::new(move |level, name, fields| {
                seen.lock().unwrap().push((level, name.to_string(), fields))
            })
        };
        assert_eq!(
            persist_contact(None, Arc::clone(&status), Arc::clone(&sink))(1_000),
            Persisted::Skipped,
            "no cache"
        );
        let dir = CacheDir::new("persist");
        let persist = persist_contact(Some(dir.open()), Arc::clone(&status), Arc::clone(&sink));
        assert_eq!(persist(1_000), Persisted::Skipped, "nothing serves yet");
        assert!(!dir.0.join("contact.v1").exists());
        let snapshot = cacheable(1, &["routing", "managed"], 0);
        status.set_active(&snapshot.deployment_set_id, &snapshot.revision);
        assert_eq!(persist(2_000), Persisted::Written);
        let written = std::fs::read_to_string(dir.0.join("contact.v1")).unwrap();
        assert!(
            written.contains(&format!("\"source_id\":\"control-plane:{SET}\""))
                && written.contains("\"last_contact_at_ms\":2000"),
            "{written}"
        );
        std::fs::set_permissions(&dir.0, std::fs::Permissions::from_mode(0o500)).unwrap();
        assert_eq!(persist(3_000), Persisted::Failed, "an unwritable directory");
        assert_eq!(persist(4_000), Persisted::Failed, "still unwritable");
        {
            let seen = seen.lock().unwrap();
            assert_eq!(seen.len(), 1, "one warning per streak: {seen:?}");
            let (level, name, fields) = &seen[0];
            assert_eq!(
                (*level, name.as_str()),
                (EventLevel::Warn, "cache_write_failed")
            );
            assert_eq!(fields["file"], "contact.v1");
            assert!(fields["io"].is_string());
            assert_eq!(fields.as_object().unwrap().len(), 2, "no path in the event");
        }
        // A success ends the streak; the next failure is reported again.
        std::fs::set_permissions(&dir.0, std::fs::Permissions::from_mode(0o700)).unwrap();
        assert_eq!(persist(5_000), Persisted::Written);
        std::fs::set_permissions(&dir.0, std::fs::Permissions::from_mode(0o500)).unwrap();
        assert_eq!(persist(6_000), Persisted::Failed);
        assert_eq!(seen.lock().unwrap().len(), 2);
        std::fs::set_permissions(&dir.0, std::fs::Permissions::from_mode(0o700)).unwrap();
    }

    /// C3 spec §10.4 step 1: an intact and a servable cache both set the
    /// fencing floor to their revision and restore the staleness anchor;
    /// only a servable one is offered for serving.
    #[test]
    fn load_startup_fences_with_an_intact_or_a_servable_cache_and_restores_the_contact() {
        let wait = Duration::from_secs(15);
        let status = ManagedStatus::new("edge-1", "https://127.0.0.1:8471");
        status.configure(
            Settings {
                cache_enabled: true,
                cache_directory: "/var/lib/gateway/managed".into(),
                wait_seconds: 15,
                health_address: None,
            },
            Arc::new(tracker()),
        );
        let staleness = tracker();
        let startup = load_startup(None, &status, &staleness, wait);
        assert!(startup.floor.is_none() && startup.cached.is_none());
        assert_eq!(staleness.last_contact_wall_ms(), None);

        for (label, capabilities, servable) in [
            ("servable", &["routing", "managed"][..], true),
            ("intact", &["routing", "teleport"][..], false),
        ] {
            let dir = CacheDir::new(label);
            let cache = dir.open();
            let snapshot = cacheable(7, capabilities, 0);
            let stored_at = cache.store(&snapshot).unwrap();
            let staleness = tracker();
            let startup = load_startup(Some(&cache), &status, &staleness, wait);
            assert_eq!(startup.floor, Some(snapshot.revision.clone()), "{label}");
            assert_eq!(startup.cached.is_some(), servable, "{label}");
            assert_eq!(startup.wait, wait);
            assert_eq!(staleness.last_contact_wall_ms(), Some(stored_at), "{label}");
            assert_eq!(
                status.to_json()["cache"]["last_load"]["result"],
                Value::from(label)
            );
        }
    }

    /// The source kind of the bootstrap reaches the cache through
    /// `open_cache`: a cache written by a control-plane node fences and
    /// serves a control-plane node, and is refused (and left on disk) by a
    /// node started for the Kubernetes source.
    #[test]
    fn open_cache_gives_the_cache_the_source_kind_of_the_bootstrap() {
        let dir = CacheDir::new("source-kind");
        let snapshot = cacheable(7, &["routing", "managed"], 0);
        dir.open().store(&snapshot).unwrap();
        let wait = Duration::from_secs(15);
        let status = ManagedStatus::new("edge-1", "https://127.0.0.1:8471");
        status.configure(
            Settings {
                cache_enabled: true,
                cache_directory: dir.0.display().to_string(),
                wait_seconds: 15,
                health_address: None,
            },
            Arc::new(tracker()),
        );
        for (source, own) in [("control-plane", true), ("kubernetes", false)] {
            let mut doc = bootstrap_document();
            doc["source"] = json!(source);
            doc["cache"] = json!({ "enabled": true, "directory": dir.0 });
            let cache = open_cache(&parse_bootstrap(doc), "edge-1")
                .unwrap()
                .unwrap();
            let startup = load_startup(Some(&cache), &status, &tracker(), wait);
            assert_eq!(startup.floor.is_some(), own, "{source}");
            assert_eq!(startup.cached.is_some(), own, "{source}");
            assert_eq!(
                status.to_json()["cache"]["last_load"]["result"],
                Value::from(if own { "servable" } else { "rejected" }),
                "{source}"
            );
            assert!(
                dir.0.join("snapshot.v1").exists(),
                "{source}: the file is kept"
            );
        }
    }

    const CHILD_ENV: &str = "GATEWAYD_MANAGED_CHILD";

    /// Runs `test` (an `#[ignore]`d re-exec helper below) in a child
    /// process: the panic hook and `FATAL` are process-wide.
    fn run_child(test: &str) -> std::process::Output {
        std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", test, "--ignored", "--nocapture"])
            .env(CHILD_ENV, "1")
            .output()
            .unwrap()
    }

    fn panicking_load(_: &Bootstrap, _: &[u8]) -> Result<Loaded, Vec<Problem>> {
        panic!("secret-payload-must-not-be-logged")
    }

    /// Re-exec helper: the startup hook is installed (`FATAL` set, as for
    /// the whole wait for the first snapshot), the first prepare panics.
    #[test]
    #[ignore = "re-exec helper for a_panic_in_the_first_prepare_is_nacked_and_the_node_keeps_waiting"]
    fn first_prepare_panic_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        serve::install_panic_hook();
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), panicking_load, tx);
        let outcome = apply.apply(&verified(b"{}"));
        let ApplyOutcome::Rejected(errors) = &outcome else {
            child_fail!("a panicking first prepare must be a NACK, got {outcome:?}")
        };
        child_check!(
            errors[0].code == "INTERNAL",
            "the NACK code is {}",
            errors[0].code
        );
        child_check!(rx.try_recv().is_err(), "a failed prepare was handed over");
        child_check!(
            apply.first.lock().unwrap().is_some(),
            "no longer waiting for a first snapshot"
        );
        println!("NACKED");
        // Containment ends with the prepare: this thread is fatal again.
        panic!("secret-payload-must-not-be-logged");
    }

    #[test]
    fn a_panic_in_the_first_prepare_is_nacked_and_the_node_keeps_waiting() {
        let out = run_child("managed::tests::first_prepare_panic_child");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        let both = format!("stdout:\n{stdout}\nstderr:\n{stderr}");
        assert!(stdout.contains("NACKED"), "{both}");
        assert_eq!(out.status.code(), Some(3), "{both}");
        let panics: Vec<&str> = stderr
            .lines()
            .filter(|l| l.contains("\"event\":\"runtime_panic\""))
            .collect();
        assert_eq!(panics.len(), 2, "{both}");
        assert!(panics[0].contains("\"fatal\":false"), "{both}");
        assert!(panics[1].contains("\"fatal\":true"), "{both}");
        assert!(!stderr.contains("secret-payload"), "{both}");
    }

    /// The minimal example with its listener on a free port.
    fn minimal(edit: impl FnOnce(&mut serde_json::Value)) -> Vec<u8> {
        let port = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap()
            .port();
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ))
        .unwrap();
        doc["spec"]["listeners"][0]["address"] = json!(format!("127.0.0.1:{port}"));
        edit(&mut doc);
        serde_json::to_vec(&doc).unwrap()
    }

    #[test]
    fn snapshot_values_for_bootstrap_fields_are_ignored_field_by_field() {
        let b = bootstrap();
        let same = load_snapshot(&b, &minimal(|_| {})).unwrap();
        assert!(ignored_fields(&same.config, &b.admin_socket, b.metrics_address).is_empty());
        let other = load_snapshot(
            &b,
            &minimal(|doc| {
                doc["spec"]["admin"]["socket_path"] = json!("/run/other/admin.sock");
                doc["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:9191");
            }),
        )
        .unwrap();
        assert_eq!(
            ignored_fields(&other.config, &b.admin_socket, b.metrics_address),
            ["/spec/admin/socket_path", "/spec/telemetry/metrics_address"]
        );
    }

    /// Released by the test below; the load then refuses the snapshot.
    static RELEASE: AtomicBool = AtomicBool::new(false);

    fn held_load(_: &Bootstrap, _: &[u8]) -> Result<Loaded, Vec<Problem>> {
        while !RELEASE.load(Ordering::SeqCst) {
            std::thread::sleep(Duration::from_millis(5));
        }
        Err(vec![Problem::new("INVALID_VALUE", "/spec", "refused")])
    }

    /// Releases the held load when dropped, so a failing assertion cannot
    /// leave the abandoned prepare spinning for the rest of the test run.
    struct Release;

    impl Drop for Release {
        fn drop(&mut self) {
            RELEASE.store(true, Ordering::SeqCst);
        }
    }

    #[test]
    fn a_first_prepare_past_its_deadline_is_nacked_and_blocks_the_next_until_it_ends() {
        let _release = Release;
        let (tx, _rx) = mpsc::channel();
        let mut apply = ManagedApply::new(bootstrap(), held_load, tx);
        apply.prepare_timeout = Duration::from_millis(200);
        let code = |outcome: ApplyOutcome| match outcome {
            ApplyOutcome::Rejected(errors) => errors[0].code.clone(),
            ApplyOutcome::Applied => "ACK".into(),
        };
        let started = std::time::Instant::now();
        assert_eq!(code(apply.apply(&verified(b"{}"))), "PREPARE_TIMEOUT");
        assert!(started.elapsed() >= Duration::from_millis(200));
        assert_eq!(code(apply.apply(&verified(b"{}"))), "RELOAD_BUSY");
        RELEASE.store(true, Ordering::SeqCst);
        let give_up = std::time::Instant::now() + Duration::from_secs(10);
        while apply
            .stuck
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|t| !t.is_finished())
        {
            assert!(
                std::time::Instant::now() < give_up,
                "the released prepare did not finish"
            );
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(code(apply.apply(&verified(b"{}"))), "INVALID_VALUE");
        assert!(apply.first.lock().unwrap().is_some(), "still waiting");
    }

    #[test]
    fn snapshot_paths_outside_the_allowed_roots_are_refused_with_their_pointers() {
        let b = bootstrap();
        let codes = |edit: fn(&mut serde_json::Value)| -> Vec<(String, String)> {
            match load_snapshot(&b, &minimal(edit)) {
                Ok(_) => vec![],
                Err(problems) => problems
                    .into_iter()
                    .map(|p| (p.code.to_string(), p.pointer))
                    .collect(),
            }
        };
        assert!(codes(|_| {}).is_empty());
        assert!(codes(|doc| doc["spec"]["plugin_root"] = json!("plugins")).is_empty());
        assert_eq!(
            codes(|doc| doc["spec"]["plugin_root"] = json!("../other")),
            [(
                "PATH_NOT_ALLOWED".to_string(),
                "/spec/plugin_root".to_string()
            )]
        );
        assert_eq!(
            codes(|doc| {
                doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
                doc["spec"]["listeners"][0]["tls"] = json!({
                    "certificate_file": "/etc/elsewhere/tls.crt",
                    "private_key_file": "/etc/gateway/node.key",
                });
            }),
            [
                (
                    "PATH_NOT_ALLOWED".to_string(),
                    "/spec/listeners/0/tls/certificate_file".to_string()
                ),
                (
                    "PATH_NOT_ALLOWED".to_string(),
                    "/spec/listeners/0/tls/private_key_file".to_string()
                ),
            ],
            "outside every root, and the identity key itself"
        );
        assert_eq!(
            codes(|doc| doc["spec"]["backends"][0]["tls"] = json!({
                "enabled": true,
                "server_name": "echo.internal",
                "ca_file": "/etc/gateway/../../root/ca.pem",
            })),
            [(
                "PATH_NOT_ALLOWED".to_string(),
                "/spec/backends/0/tls/ca_file".to_string()
            )]
        );
        // The client CA bundle of a listener is confined too, and a reference names no path.
        assert!(
            codes(|doc| {
                doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
                doc["spec"]["listeners"][0]["tls"] = json!({
                    "certificate_file": "/etc/gateway/tls.crt",
                    "private_key_file": "/etc/gateway/tls.key",
                });
                doc["spec"]["listeners"][0]["client_auth"] =
                    json!({"ca_file": "/etc/gateway/clients.pem"});
            })
            .is_empty()
        );
        assert_eq!(
            codes(|doc| {
                doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
                doc["spec"]["listeners"][0]["tls"] = json!({
                    "certificate_file": "/etc/gateway/tls.crt",
                    "private_key_file": "/etc/gateway/tls.key",
                });
                doc["spec"]["listeners"][0]["client_auth"] =
                    json!({"ca_file": "/etc/elsewhere/clients.pem"});
            }),
            [(
                "PATH_NOT_ALLOWED".to_string(),
                "/spec/listeners/0/client_auth/ca_file".to_string()
            )]
        );
        assert!(
            codes(|doc| {
                doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
                doc["spec"]["listeners"][0]["tls"] = json!({
                    "certificate_file": "/etc/gateway/tls.crt",
                    "private_key_file": "/etc/gateway/tls.key",
                });
                doc["spec"]["listeners"][0]["client_auth"] = json!({"ca_ref": "client-ca"});
            })
            .is_empty()
        );
    }

    #[test]
    fn an_introspection_ca_file_is_confined_like_the_other_files_of_the_node() {
        let b = bootstrap();
        let codes = |ca_file: &'static str| -> Vec<(String, String)> {
            let bytes = minimal(|doc| {
                doc["spec"]["policies"] = json!([{
                    "id": "idp", "kind": "introspection",
                    "endpoint": "https://idp.example.test/introspect",
                    "issuer": "https://idp.example.test", "audience": "orders",
                    "client_auth": {"type": "bearer", "token_ref": "idp-token"},
                    "allow_any_authenticated": true,
                    "ca_file": ca_file
                }]);
                doc["spec"]["routes"][0]["policy_ids"] = json!(["idp"]);
            });
            match load_snapshot(&b, &bytes) {
                Ok(_) => vec![],
                Err(problems) => problems
                    .into_iter()
                    .map(|p| (p.code.to_string(), p.pointer))
                    .collect(),
            }
        };
        assert!(codes("/etc/gateway/idp-ca.pem").is_empty());
        let refused = [(
            "PATH_NOT_ALLOWED".to_string(),
            "/spec/policies/0/ca_file".to_string(),
        )];
        assert_eq!(codes("/etc/elsewhere/idp-ca.pem"), refused);
        assert_eq!(codes("/etc/gateway/../../root/idp-ca.pem"), refused);
        // The node's own control-plane CA file can never be named: use a separate file.
        assert_eq!(codes("/etc/gateway/ca.pem"), refused);
    }

    fn first_apply() -> (
        Arc<ManagedApply>,
        mpsc::Sender<FirstSnapshot>,
        mpsc::Receiver<FirstSnapshot>,
    ) {
        let (tx, rx) = mpsc::channel();
        let apply = Arc::new(ManagedApply::new(bootstrap(), load_snapshot, tx.clone()));
        (apply, tx, rx)
    }

    fn apply_on_thread(
        apply: &Arc<ManagedApply>,
        bytes: Vec<u8>,
    ) -> std::thread::JoinHandle<ApplyOutcome> {
        let apply = Arc::clone(apply);
        std::thread::spawn(move || apply.apply(&verified(&bytes)))
    }

    /// Re-exec helper (`prepare_first` installs the process-wide hook).
    #[test]
    #[ignore = "re-exec helper for the_first_snapshot_is_handed_over_and_its_ack_waits_for_the_signal"]
    fn hand_over_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        let never = AtomicBool::new(false);

        // Prepared on the apply thread, handed to the main thread, and the
        // ACK waits until `acked` fires (fired by hand here).
        let (apply, _tx, rx) = first_apply();
        let bytes = minimal(|_| {});
        let sha256 = load_snapshot(&bootstrap(), &bytes).unwrap().sha256;
        let applier = apply_on_thread(&apply, bytes);
        let Some(handed) = wait_for_first(&rx, &never) else {
            child_fail!("no first snapshot was handed over")
        };
        child_check!(
            handed.sha256 == sha256,
            "handed over {} instead of {sha256}",
            handed.sha256
        );
        std::thread::sleep(Duration::from_millis(200));
        child_check!(!applier.is_finished(), "ACKed before `acked` fired");
        child_check!(
            handed.acked.send(()).is_ok(),
            "the apply stopped waiting for `acked`"
        );
        let outcome = applier.join();
        child_check!(
            matches!(outcome, Ok(ApplyOutcome::Applied)),
            "the first apply gave {outcome:?}"
        );
        child_check!(
            apply.first.lock().unwrap().is_none(),
            "the first snapshot can be handed over again"
        );
        drop(handed);
        println!("HANDED");

        // A stop that raced the hand-over wins: the snapshot is queued and
        // stop is up when the main thread looks; it is NACKed SHUTTING_DOWN.
        let (apply, tx, rx) = first_apply();
        let applier = apply_on_thread(&apply, minimal(|_| {}));
        let Ok(handed) = rx.recv_timeout(Duration::from_secs(10)) else {
            child_fail!("the second first snapshot was not handed over")
        };
        child_check!(tx.send(handed).is_ok(), "cannot queue the snapshot again");
        let stop = AtomicBool::new(true);
        child_check!(
            wait_for_first(&rx, &stop).is_none(),
            "a stop at the hand-over did not win"
        );
        let outcome = applier.join();
        let Ok(ApplyOutcome::Rejected(errors)) = &outcome else {
            child_fail!("a stop at the hand-over must be a NACK, got {outcome:?}")
        };
        child_check!(
            errors[0].code == "SHUTTING_DOWN",
            "the NACK code is {}",
            errors[0].code
        );
        println!("STOPPED");
    }

    /// The apply side of the hand-over: the digest is handed over, the ACK
    /// waits for the `acked` signal (fired by hand here), and a stop that
    /// races the hand-over is a NACK. The readiness thread firing `acked`
    /// and `early_stop` reaching `run_args` need a real control plane and
    /// are covered by the end-to-end tests.
    #[test]
    fn the_first_snapshot_is_handed_over_and_its_ack_waits_for_the_signal() {
        let out = run_child("managed::tests::hand_over_child");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        let both = format!("stdout:\n{stdout}\nstderr:\n{stderr}");
        assert_eq!(out.status.code(), Some(0), "{both}");
        assert!(
            stdout.contains("HANDED") && stdout.contains("STOPPED"),
            "{both}"
        );
    }
}
