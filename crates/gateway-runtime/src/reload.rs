//! Atomic reload (spec §3.1): load → capability gate → restart check →
//! prepare on its own thread with a deadline → JWKS prefetch → publish →
//! retire. Never runs on a Pingora worker. Any failure before publish keeps
//! the active generation.

use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, TryLockError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::{CompiledConfig, Problem};
use serde_json::json;

use crate::capability::{Mode, managed_warnings, startup_warnings, unavailable_capabilities_in};
use crate::events::{Level, Telemetry, emit};
use crate::generation::{GenerationTracker, Prepared, Reset, guarded, wait_for_jwks};
use crate::health::HealthProbes;
use crate::jwks_refresh::JwksRefreshers;
use crate::restart::restart_required;
use crate::snapshot::{Snapshot, SnapshotStore};

/// Longest a prepare may take before the reload reports `timeout`.
pub const PREPARE_TIMEOUT: Duration = Duration::from_secs(30);
/// Longest a reload waits for new JWKS caches before publishing anyway.
pub const JWKS_PREFETCH: Duration = Duration::from_secs(5);

/// A configuration file read and compiled for a reload.
pub struct Loaded {
    pub config: CompiledConfig,
    /// Lower-case hex SHA-256 of the file bytes.
    pub sha256: String,
}

/// Reads and compiles the configuration file.
pub type Loader = dyn Fn(&Path) -> Result<Loaded, Vec<Problem>> + Send + Sync;

/// Compiles configuration bytes received from the control plane (managed
/// mode), on the same compile path as `Loader`. `apply_bytes` does not cap
/// the size itself: gatewayd's implementation (`config_file::compile_bytes`)
/// refuses more than 4 MiB, and the managed client already enforces that cap
/// before (`envelope::verify`, `run_apply`).
pub type BytesLoader = dyn Fn(&[u8]) -> Result<Loaded, Vec<Problem>> + Send + Sync;

/// The changes a reload cannot apply in place: `restart_required` for a
/// file, `restart_required_managed` for control-plane snapshots.
pub type RestartCheck = fn(&CompiledConfig, &CompiledConfig) -> Vec<Problem>;

/// Prepares a configuration as a generation, given the active snapshot.
pub type PrepareFn =
    dyn Fn(CompiledConfig, u64, &Path, &Arc<Snapshot>) -> Result<Prepared, Problem> + Send + Sync;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Trigger {
    Admin,
    Signal,
    /// A snapshot from the control plane (C2).
    Managed,
}

impl Trigger {
    pub fn as_str(self) -> &'static str {
        match self {
            Trigger::Admin => "admin",
            Trigger::Signal => "sighup",
            Trigger::Managed => "managed",
        }
    }
}

#[derive(Debug)]
pub enum ReloadOutcome {
    Applied {
        generation: u64,
        previous: u64,
        changed: bool,
        warnings: Vec<Problem>,
    },
    /// The file is unreadable or invalid, or preparing it failed.
    Invalid(Vec<Problem>),
    RestartRequired(Vec<Problem>),
    /// Another reload is running (admin reloads do not wait), or an earlier
    /// prepare that timed out has not finished yet.
    Busy,
    NotReady,
    ShuttingDown,
    Timeout,
    Internal,
}

impl ReloadOutcome {
    /// Closed set: `ok`, `invalid`, `restart_required`, `busy`, `not_ready`,
    /// `shutting_down`, `timeout`, `internal`.
    pub fn result(&self) -> &'static str {
        match self {
            ReloadOutcome::Applied { .. } => "ok",
            ReloadOutcome::Invalid(_) => "invalid",
            ReloadOutcome::RestartRequired(_) => "restart_required",
            ReloadOutcome::Busy => "busy",
            ReloadOutcome::NotReady => "not_ready",
            ReloadOutcome::ShuttingDown => "shutting_down",
            ReloadOutcome::Timeout => "timeout",
            ReloadOutcome::Internal => "internal",
        }
    }

    pub fn problems(&self) -> &[Problem] {
        match self {
            ReloadOutcome::Invalid(problems) | ReloadOutcome::RestartRequired(problems) => problems,
            _ => &[],
        }
    }
}

/// The outcome of the last reload that ran (not `busy`).
#[derive(Debug, Clone)]
pub struct ReloadReport {
    pub at_ms: u64,
    pub trigger: Trigger,
    pub result: &'static str,
    pub problems: Vec<Problem>,
}

/// The active generation as `/v1/status` reports it.
#[derive(Debug, Clone)]
pub struct ActiveInfo {
    pub generation: u64,
    pub config_sha256: String,
    pub activated_at_ms: u64,
}

pub struct ReloaderParts {
    /// The canonical configuration path (fixed at startup).
    pub path: PathBuf,
    pub loader: Box<Loader>,
    pub prepare: Box<PrepareFn>,
    pub prepare_timeout: Duration,
    pub store: Arc<SnapshotStore>,
    pub tracker: Arc<GenerationTracker>,
    pub telemetry: Arc<dyn Telemetry>,
    /// Set by the readiness thread once every listener accepts.
    pub ready: Arc<AtomicBool>,
    /// Set when a shutdown signal arrived.
    pub shutting_down: Arc<AtomicBool>,
    pub initial_sha256: String,
    /// The process-wide JWKS refresher; every prepared generation's caches
    /// are added to it (a carried-over cache already has its task).
    pub jwks: Arc<JwksRefreshers>,
    /// The process-wide probe scheduler (E3). Every published generation's
    /// endpoints with `active` health are registered with it; a
    /// carried-over endpoint already has its task.
    pub health: Arc<HealthProbes>,
}

struct State {
    active: ActiveInfo,
    last: Option<ReloadReport>,
}

pub struct Reloader {
    path: PathBuf,
    config_dir: PathBuf,
    loader: Box<Loader>,
    bytes_loader: Option<Box<BytesLoader>>,
    restart_check: RestartCheck,
    prepare: Arc<PrepareFn>,
    prepare_timeout: Duration,
    store: Arc<SnapshotStore>,
    tracker: Arc<GenerationTracker>,
    telemetry: Arc<dyn Telemetry>,
    ready: Arc<AtomicBool>,
    shutting_down: Arc<AtomicBool>,
    jwks: Arc<JwksRefreshers>,
    health: Arc<HealthProbes>,
    running: Mutex<()>,
    /// The thread of a prepare that outlived its deadline. While it runs,
    /// every reload is `busy`: at most one such thread exists, it never
    /// overlaps another prepare, and it cannot pin old generations for long.
    stuck_prepare: Mutex<Option<JoinHandle<()>>>,
    state: Mutex<State>,
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

enum PrepareError {
    /// The prepare thread is still running.
    Timeout(JoinHandle<()>),
    Panicked,
}

impl Reloader {
    /// A reloader for a configuration file (`gatewayd serve --config`).
    pub fn new(parts: ReloaderParts) -> Self {
        Self::build(parts, None, restart_required)
    }

    /// A reloader for control-plane snapshots (`gatewayd serve --managed`):
    /// `apply_bytes` compiles with `bytes_loader`, and the restart check
    /// ignores the bootstrap-owned admin socket and metrics address.
    /// `parts.path` is the bootstrap file; snapshot-relative paths resolve
    /// against its directory. `parts.loader` is never called.
    pub fn new_managed(parts: ReloaderParts, bytes_loader: Box<BytesLoader>) -> Self {
        Self::build(
            parts,
            Some(bytes_loader),
            crate::restart::restart_required_managed,
        )
    }

    fn build(
        parts: ReloaderParts,
        bytes_loader: Option<Box<BytesLoader>>,
        restart_check: RestartCheck,
    ) -> Self {
        let config_dir = parts
            .path
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| PathBuf::from("/"));
        let generation = parts.store.load().generation();
        Self {
            path: parts.path,
            config_dir,
            loader: parts.loader,
            bytes_loader,
            restart_check,
            prepare: Arc::from(parts.prepare),
            prepare_timeout: parts.prepare_timeout,
            store: parts.store,
            tracker: parts.tracker,
            telemetry: parts.telemetry,
            ready: parts.ready,
            shutting_down: parts.shutting_down,
            jwks: parts.jwks,
            health: parts.health,
            running: Mutex::new(()),
            stuck_prepare: Mutex::new(None),
            state: Mutex::new(State {
                active: ActiveInfo {
                    generation,
                    config_sha256: parts.initial_sha256,
                    activated_at_ms: now_ms(),
                },
                last: None,
            }),
        }
    }

    fn lock_state(&self) -> std::sync::MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn active(&self) -> ActiveInfo {
        self.lock_state().active.clone()
    }

    pub fn last(&self) -> Option<ReloadReport> {
        self.lock_state().last.clone()
    }

    pub fn tracker(&self) -> &Arc<GenerationTracker> {
        &self.tracker
    }

    /// Runs one reload. With `wait` false (admin) a running reload makes this
    /// one `Busy`; with `wait` true (SIGHUP) it runs after the running one.
    /// `Internal` on a managed reloader, which has no file to read (C3
    /// §10.9, review A20): its configuration comes only through
    /// `apply_bytes`.
    pub fn reload(&self, trigger: Trigger, wait: bool) -> ReloadOutcome {
        if self.bytes_loader.is_some() {
            return self.finish(trigger, ReloadOutcome::Internal);
        }
        self.reload_with(trigger, wait, &|| (self.loader)(&self.path))
    }

    /// Applies configuration bytes from the control plane through the same
    /// stages as `reload` (managed mode). Waits for a running apply; only a
    /// prepare stuck past its deadline makes it `Busy`. `Internal` when this
    /// reloader was not built with `new_managed`.
    pub fn apply_bytes(&self, trigger: Trigger, bytes: &[u8]) -> ReloadOutcome {
        let Some(bytes_loader) = self.bytes_loader.as_ref() else {
            return self.finish(trigger, ReloadOutcome::Internal);
        };
        self.reload_with(trigger, true, &|| bytes_loader(bytes))
    }

    fn reload_with(
        &self,
        trigger: Trigger,
        wait: bool,
        load: &dyn Fn() -> Result<Loaded, Vec<Problem>>,
    ) -> ReloadOutcome {
        if !self.ready.load(Ordering::SeqCst) {
            return self.finish(trigger, ReloadOutcome::NotReady);
        }
        if self.shutting_down.load(Ordering::SeqCst) {
            return self.finish(trigger, ReloadOutcome::ShuttingDown);
        }
        let _running = if wait {
            self.running.lock().unwrap_or_else(|e| e.into_inner())
        } else {
            match self.running.try_lock() {
                Ok(guard) => guard,
                Err(TryLockError::WouldBlock) => {
                    return self.finish(trigger, ReloadOutcome::Busy);
                }
                Err(TryLockError::Poisoned(e)) => e.into_inner(),
            }
        };
        // A reload that waited for the lock may have waited past SIGTERM.
        if self.shutting_down.load(Ordering::SeqCst) {
            return self.finish(trigger, ReloadOutcome::ShuttingDown);
        }
        // A panic anywhere in the pipeline (a post-publish hook included) is
        // outcome `internal`: the caller gets an answer, `last` is updated and
        // the SIGHUP thread survives.
        let outcome = catch_unwind(AssertUnwindSafe(|| self.run(load))).unwrap_or_else(|_| {
            emit(
                Level::Error,
                "reload_panicked",
                json!({ "trigger": trigger.as_str() }),
            );
            ReloadOutcome::Internal
        });
        self.finish(trigger, outcome)
    }

    /// True while a prepare that timed out is still running.
    fn prepare_is_stuck(&self) -> bool {
        let mut stuck = self.stuck_prepare.lock().unwrap_or_else(|e| e.into_inner());
        match stuck.as_ref() {
            Some(handle) if !handle.is_finished() => true,
            Some(_) => {
                // Finished: reap it (this does not block).
                if let Some(handle) = stuck.take() {
                    let _ = handle.join();
                }
                false
            }
            None => false,
        }
    }

    fn run(&self, load: &dyn Fn() -> Result<Loaded, Vec<Problem>>) -> ReloadOutcome {
        if self.prepare_is_stuck() {
            return ReloadOutcome::Busy;
        }
        match load() {
            Ok(loaded) => self.run_loaded(loaded),
            Err(problems) => ReloadOutcome::Invalid(problems),
        }
    }

    /// Every stage after load, shared by `reload` and `apply_bytes`.
    fn run_loaded(&self, loaded: Loaded) -> ReloadOutcome {
        let mode = if self.bytes_loader.is_some() {
            Mode::Managed
        } else {
            Mode::Standalone
        };
        let unavailable = unavailable_capabilities_in(&loaded.config, mode);
        if !unavailable.is_empty() {
            return ReloadOutcome::Invalid(unavailable);
        }
        let active = self.store.load();
        let restart = (self.restart_check)(active.config(), &loaded.config);
        if !restart.is_empty() {
            return ReloadOutcome::RestartRequired(restart);
        }
        let mut warnings = startup_warnings(&loaded.config);
        if mode == Mode::Managed {
            warnings.extend(managed_warnings(&loaded.config));
        }
        let previous = active.generation();
        let prepared = match self.prepare_with_deadline(loaded.config, previous + 1, active) {
            Ok(Ok(prepared)) => prepared,
            Ok(Err(problem)) => return ReloadOutcome::Invalid(vec![problem]),
            Err(PrepareError::Timeout(handle)) => {
                *self.stuck_prepare.lock().unwrap_or_else(|e| e.into_inner()) = Some(handle);
                return ReloadOutcome::Timeout;
            }
            Err(PrepareError::Panicked) => return ReloadOutcome::Internal,
        };
        self.jwks
            .add(prepared.generation.snapshot.policies().jwks_sources());
        wait_for_jwks(&prepared.generation, JWKS_PREFETCH);
        // Shutdown may have started during the prepare and the JWKS wait.
        // `prepared` is dropped here, on the reload thread.
        if self.shutting_down.load(Ordering::SeqCst) {
            return ReloadOutcome::ShuttingDown;
        }
        let snapshot = Arc::clone(&prepared.generation.snapshot);
        if self.store.publish_shared(Arc::clone(&snapshot)).is_err() {
            return ReloadOutcome::Internal;
        }
        // Report the new generation before anything that could panic runs.
        let changed = {
            let mut state = self.lock_state();
            let changed = state.active.config_sha256 != loaded.sha256;
            state.active = ActiveInfo {
                generation: snapshot.generation(),
                config_sha256: loaded.sha256,
                activated_at_ms: now_ms(),
            };
            changed
        };
        self.tracker.activate(prepared.generation, Instant::now());
        // The generation is published: a panicking hook is logged and the
        // reload still reports `applied`. `config_published` applies the new
        // log level first, so the `state_reset` lines below and the `reload`
        // line follow the level this reload applies.
        guarded("config_published", || {
            self.telemetry.config_published(snapshot.config())
        });
        // Only now, once published: a candidate refused earlier never
        // probes. After `config_published`, which tells the metrics registry
        // the new backend ids, so a first probe sample is never dropped.
        self.health.add(snapshot.probe_targets());
        // One `state_reset` event line per reset, through the level-filtered
        // event queue. The telemetry hook is told too; the gateway's own
        // implementation counts nothing (no metric), so the line is the only
        // record.
        for reset in &prepared.resets {
            emit(Level::Info, "state_reset", state_reset_fields(reset));
            guarded("state_reset", || {
                self.telemetry.state_reset(reset.kind, &reset.id)
            });
        }
        guarded("retained_generations", || {
            self.telemetry
                .retained_generations(self.tracker.retained().len() as u64)
        });
        ReloadOutcome::Applied {
            generation: snapshot.generation(),
            previous,
            changed,
            warnings,
        }
    }

    /// Runs `prepare` on its own thread and waits at most `prepare_timeout`.
    /// A timed-out prepare keeps running (its result is dropped on its thread);
    /// its handle goes back to the caller, which refuses reloads until it ends.
    fn prepare_with_deadline(
        &self,
        config: CompiledConfig,
        generation: u64,
        active: Arc<Snapshot>,
    ) -> Result<Result<Prepared, Problem>, PrepareError> {
        let (tx, rx) = mpsc::sync_channel(1);
        let prepare = Arc::clone(&self.prepare);
        let dir = self.config_dir.clone();
        let handle = std::thread::Builder::new()
            .name("reload-prepare".into())
            .spawn(move || {
                let _ = tx.send(prepare(config, generation, &dir, &active));
            })
            .map_err(|_| PrepareError::Panicked)?;
        match rx.recv_timeout(self.prepare_timeout) {
            Ok(result) => {
                let _ = handle.join();
                Ok(result)
            }
            Err(RecvTimeoutError::Timeout) => Err(PrepareError::Timeout(handle)),
            Err(RecvTimeoutError::Disconnected) => Err(PrepareError::Panicked),
        }
    }

    /// Records the outcome, logs one `reload` event and reports the result.
    fn finish(&self, trigger: Trigger, outcome: ReloadOutcome) -> ReloadOutcome {
        let result = outcome.result();
        let problems: Vec<_> = outcome
            .problems()
            .iter()
            .map(|p| json!({ "code": p.code, "pointer": p.pointer }))
            .collect();
        let mut fields =
            json!({ "trigger": trigger.as_str(), "result": result, "problems": problems });
        if let ReloadOutcome::Applied {
            generation,
            previous,
            changed,
            ..
        } = &outcome
        {
            fields["generation"] = json!(generation);
            fields["previous"] = json!(previous);
            fields["changed"] = json!(changed);
        }
        let level = if matches!(outcome, ReloadOutcome::Applied { .. }) {
            Level::Info
        } else {
            Level::Warn
        };
        emit(level, "reload", fields);
        // A `busy` answer is logged but is not a reload that ran.
        if !matches!(outcome, ReloadOutcome::Busy) {
            guarded("reload_result", || self.telemetry.reload_result(result));
            self.lock_state().last = Some(ReloadReport {
                at_ms: now_ms(),
                trigger,
                result,
                problems: outcome.problems().to_vec(),
            });
        }
        outcome
    }
}

/// Fields of a `state_reset` line: `kind` and `id`, plus `endpoint` (the
/// address as written) for an `upstream_health` reset only.
fn state_reset_fields(reset: &Reset) -> serde_json::Value {
    let mut fields = json!({ "kind": reset.kind, "id": reset.id });
    if let Some(endpoint) = &reset.endpoint {
        fields["endpoint"] = json!(endpoint);
    }
    fields
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::events::NoTelemetry;
    use crate::generation::{Generation, prepare_generation};
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    const MINIMAL: &str = include_str!("../../../examples/standalone/gateway-minimal.json");

    fn compile(bytes: &[u8]) -> Result<Loaded, Vec<Problem>> {
        let native = parse_config(bytes).map_err(|e| e.problems)?;
        let config =
            compile_config(native, &CompileContext::standalone()).map_err(|e| e.problems)?;
        let sha256 = openssl::sha::sha256(bytes)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        Ok(Loaded { config, sha256 })
    }

    fn parts() -> ReloaderParts {
        let first = Snapshot::prepare(compile(MINIMAL.as_bytes()).ok().unwrap().config, 1).unwrap();
        let generation = Generation::new(first);
        ReloaderParts {
            path: PathBuf::from("/etc/gateway/bootstrap.json"),
            loader: Box::new(|_| Err(Vec::new())),
            prepare: Box::new(prepare_generation),
            prepare_timeout: PREPARE_TIMEOUT,
            store: Arc::new(SnapshotStore::new_shared(Arc::clone(&generation.snapshot))),
            tracker: Arc::new(GenerationTracker::new(generation)),
            telemetry: Arc::new(NoTelemetry),
            ready: Arc::new(AtomicBool::new(true)),
            shutting_down: Arc::new(AtomicBool::new(false)),
            initial_sha256: "first".into(),
            jwks: JwksRefreshers::start().unwrap(),
            health: HealthProbes::start(Arc::new(NoTelemetry)).unwrap(),
        }
    }

    fn doc() -> Value {
        serde_json::from_str(MINIMAL).unwrap()
    }

    fn bytes(doc: &Value) -> Vec<u8> {
        serde_json::to_vec(doc).unwrap()
    }

    #[test]
    fn apply_bytes_runs_the_reload_pipeline_with_the_managed_trigger() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let mut next = doc();
        next["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
        let payload = bytes(&next);
        let outcome = reloader.apply_bytes(Trigger::Managed, &payload);
        assert!(
            matches!(
                outcome,
                ReloadOutcome::Applied {
                    generation: 2,
                    previous: 1,
                    changed: true,
                    ..
                }
            ),
            "{outcome:?}"
        );
        assert_eq!(reloader.active().generation, 2);
        assert_eq!(
            reloader.active().config_sha256,
            compile(&payload).ok().unwrap().sha256
        );
        let last = reloader.last().unwrap();
        assert_eq!((last.trigger.as_str(), last.result), ("managed", "ok"));
    }

    #[test]
    fn a_managed_snapshot_that_binds_an_unreachable_plugin_server_is_refused() {
        // Same `run_loaded` path as a file reload: the D7 handshake runs in
        // the prepare, so a server nobody listens on refuses the snapshot.
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let python = include_bytes!("../../../examples/standalone/gateway-python.json");
        let ReloadOutcome::Invalid(problems) = reloader.apply_bytes(Trigger::Managed, python)
        else {
            panic!("an unreachable plugin server must refuse the snapshot")
        };
        let seen: Vec<(&str, &str)> = problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str()))
            .collect();
        assert_eq!(
            seen,
            [("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")]
        );
        assert_eq!(reloader.active().generation, 1, "the active one is kept");
        let last = reloader.last().unwrap();
        assert_eq!((last.trigger.as_str(), last.result), ("managed", "invalid"));
    }

    #[test]
    fn invalid_bytes_and_listener_changes_keep_the_active_generation() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        assert!(matches!(
            reloader.apply_bytes(Trigger::Managed, b"{ nope"),
            ReloadOutcome::Invalid(_)
        ));
        let mut moved = doc();
        moved["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18089");
        match reloader.apply_bytes(Trigger::Managed, &bytes(&moved)) {
            ReloadOutcome::RestartRequired(problems) => {
                assert_eq!(problems[0].pointer, "/spec/listeners/0/address");
            }
            other => panic!("{other:?}"),
        }
        assert_eq!(reloader.active().generation, 1);
    }

    #[test]
    fn managed_apply_ignores_the_bootstrap_owned_fields() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let mut other = doc();
        other["spec"]["admin"]["socket_path"] = json!("/run/elsewhere/admin.sock");
        other["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:19999");
        assert!(matches!(
            reloader.apply_bytes(Trigger::Managed, &bytes(&other)),
            ReloadOutcome::Applied { .. }
        ));
    }

    #[test]
    fn a_managed_reloader_refuses_a_file_reload() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        assert!(matches!(
            reloader.reload(Trigger::Signal, true),
            ReloadOutcome::Internal
        ));
        assert_eq!(reloader.active().generation, 1);
        assert_eq!(reloader.last().unwrap().result, "internal");
    }

    #[test]
    fn a_file_reloader_refuses_bytes() {
        let reloader = Reloader::new(parts());
        assert!(matches!(
            reloader.apply_bytes(Trigger::Managed, MINIMAL.as_bytes()),
            ReloadOutcome::Internal
        ));
        assert_eq!(reloader.active().generation, 1);
    }

    #[test]
    fn a_health_reset_line_names_its_endpoint_and_a_policy_reset_does_not() {
        let health = Reset {
            kind: "upstream_health",
            id: "echo".into(),
            endpoint: Some("127.0.0.1:9000".into()),
        };
        assert_eq!(
            state_reset_fields(&health),
            json!({ "kind": "upstream_health", "id": "echo", "endpoint": "127.0.0.1:9000" })
        );
        let policy = Reset {
            kind: "rate_limit",
            id: "ip".into(),
            endpoint: None,
        };
        assert_eq!(
            state_reset_fields(&policy),
            json!({ "kind": "rate_limit", "id": "ip" })
        );
    }
}
