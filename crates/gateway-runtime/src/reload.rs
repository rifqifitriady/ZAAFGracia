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

use gateway_config::{CompiledConfig, Problem, SecretBundle};
use serde_json::json;

use crate::capability::{Mode, managed_warnings, startup_warnings, unavailable_capabilities_in};
use crate::cert_cell::listener_certs;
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
        /// The configuration document or the secret bundle differs from the
        /// active one: a snapshot that changes only a secret is a change.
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

/// `(id, version, sha256)` of every secret a generation was applied with:
/// what the reloader compares to tell a changed bundle. No values.
#[derive(Clone, Default, PartialEq, Eq)]
pub struct SecretsFingerprint(Vec<(String, String, [u8; 32])>);

impl std::fmt::Debug for SecretsFingerprint {
    // Never prints a digest: only how many secrets it covers.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "SecretsFingerprint({} secrets)", self.0.len())
    }
}

/// The fingerprint of `bundle` (sorted by id, like the bundle).
pub fn secrets_fingerprint(bundle: &SecretBundle) -> SecretsFingerprint {
    SecretsFingerprint(
        bundle
            .iter()
            .map(|e| (e.id.clone(), e.version.clone(), e.sha256))
            .collect(),
    )
}

struct State {
    active: ActiveInfo,
    /// The bundle of the active generation.
    secrets: SecretsFingerprint,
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
                secrets: SecretsFingerprint::default(),
                last: None,
            }),
        }
    }

    /// Tells the reloader which bundle its first generation was built with
    /// (a managed node; the default is an empty bundle).
    pub fn with_first_secrets(self, secrets: SecretsFingerprint) -> Self {
        self.lock_state().secrets = secrets;
        self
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
    /// §10.9): its configuration comes only through
    /// `apply_bytes`.
    pub fn reload(&self, trigger: Trigger, wait: bool) -> ReloadOutcome {
        if self.bytes_loader.is_some() {
            return self.finish(trigger, ReloadOutcome::Internal);
        }
        self.reload_with(
            trigger,
            wait,
            &|| (self.loader)(&self.path),
            &SecretBundle::empty(),
        )
    }

    /// Applies configuration bytes from the control plane through the same
    /// stages as `reload` (managed mode). Waits for a running apply; only a
    /// prepare stuck past its deadline makes it `Busy`. `Internal` when this
    /// reloader was not built with `new_managed`.
    pub fn apply_bytes(&self, trigger: Trigger, bytes: &[u8]) -> ReloadOutcome {
        self.apply_snapshot(trigger, bytes, &SecretBundle::empty())
    }

    /// `apply_bytes` with the snapshot's secret bundle: listeners that
    /// name their certificate by reference are checked against it before the
    /// generation is prepared and swap their certificate once it is published.
    pub fn apply_snapshot(
        &self,
        trigger: Trigger,
        bytes: &[u8],
        secrets: &SecretBundle,
    ) -> ReloadOutcome {
        let Some(bytes_loader) = self.bytes_loader.as_ref() else {
            return self.finish(trigger, ReloadOutcome::Internal);
        };
        self.reload_with(trigger, true, &|| bytes_loader(bytes), secrets)
    }

    fn reload_with(
        &self,
        trigger: Trigger,
        wait: bool,
        load: &dyn Fn() -> Result<Loaded, Vec<Problem>>,
        secrets: &SecretBundle,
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
        let outcome =
            catch_unwind(AssertUnwindSafe(|| self.run(load, secrets))).unwrap_or_else(|_| {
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

    fn run(
        &self,
        load: &dyn Fn() -> Result<Loaded, Vec<Problem>>,
        secrets: &SecretBundle,
    ) -> ReloadOutcome {
        if self.prepare_is_stuck() {
            return ReloadOutcome::Busy;
        }
        match load() {
            Ok(loaded) => self.run_loaded(loaded, secrets),
            Err(problems) => ReloadOutcome::Invalid(problems),
        }
    }

    /// Every stage after load, shared by `reload` and `apply_bytes`.
    fn run_loaded(&self, loaded: Loaded, secrets: &SecretBundle) -> ReloadOutcome {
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
        let ref_problems = gateway_config::check_refs(&loaded.config, secrets);
        if !ref_problems.is_empty() {
            return ReloadOutcome::Invalid(ref_problems);
        }
        // Every reference leaf is parsed and checked now; it is served only
        // once the generation that names it is published (`commit` below).
        let staged = match listener_certs().stage(&loaded.config, secrets) {
            Ok(staged) => staged.replacing(active.config()),
            Err(problems) => return ReloadOutcome::Invalid(problems),
        };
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
        // The introspection clients take their credentials from the bundle of
        // this reload. A CA file or a secret that cannot be used refuses the
        // reload, like a listener certificate does; nothing is published.
        if let Err(problem) = prepared.generation.snapshot.bind_introspection(secrets) {
            return ReloadOutcome::Invalid(vec![problem]);
        }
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
        // The generation is live: its listeners now serve the staged leaves.
        // A refused publish or a shutdown above drops `staged` and changes
        // nothing.
        staged.commit();
        // Report the new generation before anything that could panic runs.
        let changed = {
            let mut state = self.lock_state();
            let fingerprint = secrets_fingerprint(secrets);
            let changed =
                state.active.config_sha256 != loaded.sha256 || state.secrets != fingerprint;
            state.secrets = fingerprint;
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

    /// `MINIMAL` with its route behind an introspection policy named `idp`,
    /// whose client secret is the bundle entry `idp-client-secret`.
    fn introspection_doc(ca_file: Option<&str>) -> Value {
        let mut doc = doc();
        let mut policy = json!({
            "id": "idp", "kind": "introspection", "endpoint": "https://idp.example.test/introspect",
            "issuer": "https://idp.example.test", "audience": "orders",
            "client_auth": {"type": "client_secret_basic", "client_id": "gateway",
                            "client_secret_ref": "idp-client-secret"},
            "allow_any_authenticated": true
        });
        if let Some(ca_file) = ca_file {
            policy["ca_file"] = json!(ca_file);
        }
        doc["spec"]["policies"] = json!([policy]);
        doc["spec"]["routes"][0]["policy_ids"] = json!(["idp"]);
        doc
    }

    fn idp_bundle() -> SecretBundle {
        SecretBundle::from_entries(vec![secret(
            "idp-client-secret",
            b"a-long-client-secret".to_vec(),
        )])
        .unwrap()
    }

    #[test]
    fn a_snapshot_with_an_introspection_policy_gets_its_client_before_it_is_published() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let outcome = reloader.apply_snapshot(
            Trigger::Managed,
            &bytes(&introspection_doc(None)),
            &idp_bundle(),
        );
        assert!(
            matches!(outcome, ReloadOutcome::Applied { generation: 2, .. }),
            "{outcome:?}"
        );
        let active = reloader.store.load();
        assert_eq!(active.introspection().map(|set| set.len()), Some(1));
    }

    fn idp_bundle_with(value: &[u8]) -> SecretBundle {
        SecretBundle::from_entries(vec![secret("idp-client-secret", value.to_vec())]).unwrap()
    }

    /// The `Authorization` value the active generation's client for `idp` sends.
    fn idp_credential(reloader: &Reloader) -> Vec<u8> {
        reloader
            .store
            .load()
            .introspection()
            .and_then(|set| set.client("idp"))
            .and_then(|client| client.authorization_header())
            .expect("the active generation has a bound client for idp")
    }

    fn basic(secret: &[u8]) -> Vec<u8> {
        let mut pair = b"gateway:".to_vec();
        pair.extend_from_slice(secret);
        format!("Basic {}", openssl::base64::encode_block(&pair)).into_bytes()
    }

    #[test]
    fn a_reload_with_a_rotated_client_secret_builds_a_client_that_sends_the_new_secret() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let document = bytes(&introspection_doc(None));
        let first = reloader.apply_snapshot(
            Trigger::Managed,
            &document,
            &idp_bundle_with(b"the-first-client-secret"),
        );
        assert!(
            matches!(first, ReloadOutcome::Applied { generation: 2, .. }),
            "{first:?}"
        );
        assert_eq!(idp_credential(&reloader), basic(b"the-first-client-secret"));
        let before = Arc::clone(reloader.store.load().introspection().unwrap());

        // The same document, a bundle that differs only in the secret: a new generation with
        // a new set of clients, never the old one carried over with the revoked secret.
        let second = reloader.apply_snapshot(
            Trigger::Managed,
            &document,
            &idp_bundle_with(b"the-rotated-client-secret"),
        );
        assert!(
            matches!(second, ReloadOutcome::Applied { generation: 3, .. }),
            "{second:?}"
        );
        assert!(!Arc::ptr_eq(
            &before,
            reloader.store.load().introspection().unwrap()
        ));
        assert_eq!(
            idp_credential(&reloader),
            basic(b"the-rotated-client-secret")
        );

        // A bundle without the secret refuses the reload; the rotated client keeps serving.
        let third = reloader.apply_snapshot(Trigger::Managed, &document, &SecretBundle::empty());
        match third {
            ReloadOutcome::Invalid(problems) => assert_eq!(
                problems
                    .iter()
                    .map(|p| (p.code, p.pointer.clone()))
                    .collect::<Vec<_>>(),
                [(
                    gateway_config::SECRET_MISSING,
                    "/spec/policies/0/client_auth/client_secret_ref".to_string()
                )]
            ),
            other => panic!("{other:?}"),
        }
        assert_eq!(reloader.active().generation, 3);
        assert_eq!(
            idp_credential(&reloader),
            basic(b"the-rotated-client-secret")
        );
    }

    #[test]
    fn a_snapshot_whose_introspection_ca_file_cannot_be_used_is_refused_and_the_generation_stays() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let dir = std::env::temp_dir().join(format!("zaaf-reload-idp-ca-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let seen = |outcome: ReloadOutcome| match outcome {
            ReloadOutcome::Invalid(problems) => problems
                .iter()
                .map(|p| (p.code, p.pointer.clone()))
                .collect::<Vec<_>>(),
            other => panic!("{other:?}"),
        };
        // A file that is not there: never a silent fall back to the system store.
        let missing = dir.join("missing.pem");
        let doc = introspection_doc(Some(missing.to_str().unwrap()));
        assert_eq!(
            seen(reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &idp_bundle())),
            [(
                crate::tls::TLS_UNAVAILABLE,
                "/spec/policies/0/ca_file".to_string()
            )]
        );
        // A file that is not a certificate bundle.
        let junk = dir.join("junk.pem");
        std::fs::write(&junk, b"junk").unwrap();
        let doc = introspection_doc(Some(junk.to_str().unwrap()));
        assert_eq!(
            seen(reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &idp_bundle())),
            [(
                crate::tls::TLS_INVALID,
                "/spec/policies/0/ca_file".to_string()
            )]
        );
        assert_eq!(reloader.active().generation, 1);
        let last = reloader.last().unwrap();
        assert_eq!((last.trigger.as_str(), last.result), ("managed", "invalid"));
        std::fs::remove_dir_all(dir).unwrap();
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

    // The registry is process-wide, so each of these tests uses a listener id of its own.

    fn new_key() -> openssl::pkey::PKey<openssl::pkey::Private> {
        use openssl::ec::{EcGroup, EcKey};
        use openssl::nid::Nid;
        use openssl::pkey::PKey;
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
    }

    /// A self-signed certificate for `key`, valid for another `seconds`
    /// (an expired one when negative), as PEM.
    fn cert_pem(key: &openssl::pkey::PKey<openssl::pkey::Private>, seconds: i64) -> Vec<u8> {
        use openssl::asn1::Asn1Time;
        use openssl::hash::MessageDigest;
        use openssl::x509::{X509, X509NameBuilder};
        let mut name = X509NameBuilder::new().unwrap();
        name.append_entry_by_text("CN", "api.localhost").unwrap();
        let name = name.build();
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs() as i64;
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name).unwrap();
        builder.set_issuer_name(&name).unwrap();
        builder.set_pubkey(key).unwrap();
        builder
            .set_not_before(&Asn1Time::from_unix(now - 7200).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::from_unix(now + seconds).unwrap())
            .unwrap();
        builder.sign(key, MessageDigest::sha256()).unwrap();
        builder.build().to_pem().unwrap()
    }

    /// A self-signed certificate and its key, valid for another `seconds`
    /// (an expired one when negative), as the two PEM texts.
    fn pems(seconds: i64) -> (Vec<u8>, Vec<u8>) {
        let key = new_key();
        (
            cert_pem(&key, seconds),
            key.private_key_to_pem_pkcs8().unwrap(),
        )
    }

    fn secret(id: &str, pem: Vec<u8>) -> gateway_config::SecretEntry {
        gateway_config::SecretEntry {
            id: id.into(),
            version: "1".into(),
            media_type: "application/x-pem-file".into(),
            sha256: openssl::sha::sha256(&pem),
            value: gateway_config::Secret::new(pem),
        }
    }

    fn bundle_of(seconds: i64) -> SecretBundle {
        let (cert, key) = pems(seconds);
        SecretBundle::from_entries(vec![secret("edge-cert", cert), secret("edge-key", key)])
            .unwrap()
    }

    fn leaf_der(listener: &str) -> Vec<u8> {
        listener_certs().current(listener).unwrap().chain[0]
            .to_der()
            .unwrap()
    }

    /// A reloader whose first generation serves `listener` by reference with
    /// a first bundle; returns it with the document that names the secrets.
    fn reference_reloader(listener: &str, prepare: Option<Box<PrepareFn>>) -> (Reloader, Value) {
        let (reloader, doc, _settings) =
            reference_parts(listener, prepare, "127.0.0.1:8080", &bundle_of(3600));
        (reloader, doc)
    }

    /// `reference_reloader` at `address`, built from `bundle`, with the TLS
    /// settings `listener_tls_with` made for the first generation.
    fn reference_parts(
        listener: &str,
        prepare: Option<Box<PrepareFn>>,
        address: &str,
        bundle: &SecretBundle,
    ) -> (
        Reloader,
        Value,
        Vec<Option<pingora::listeners::tls::TlsSettings>>,
    ) {
        let mut doc = doc();
        doc["spec"]["listeners"][0]["address"] = json!(address);
        doc["spec"]["listeners"][0]["id"] = json!(listener);
        doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] =
            json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
        doc["spec"]["routes"][0]["listener_id"] = json!(listener);
        let loaded = compile(&bytes(&doc)).ok().unwrap();
        let (first, first_sha256) = (loaded.config, loaded.sha256);
        let settings =
            crate::tls::listener_tls_with(&first.listeners, bundle, listener_certs()).unwrap();
        let snapshot = Snapshot::prepare(first, 1).unwrap();
        let generation = Generation::new(snapshot);
        let mut parts = parts();
        parts.initial_sha256 = first_sha256;
        parts.store = Arc::new(SnapshotStore::new_shared(Arc::clone(&generation.snapshot)));
        parts.tracker = Arc::new(GenerationTracker::new(generation));
        if let Some(prepare) = prepare {
            parts.prepare = prepare;
        }
        let reloader = Reloader::new_managed(parts, Box::new(compile))
            .with_first_secrets(secrets_fingerprint(bundle));
        (reloader, doc, settings)
    }

    #[test]
    fn a_new_bundle_rotates_the_certificate_once_its_generation_is_published() {
        let (reloader, doc) = reference_reloader("rot-ok", None);
        let before = leaf_der("rot-ok");
        let outcome = reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &bundle_of(3600));
        assert!(
            matches!(outcome, ReloadOutcome::Applied { generation: 2, .. }),
            "{outcome:?}"
        );
        assert_ne!(leaf_der("rot-ok"), before);
        // The references may change too, and an unchanged document still rotates.
        let mut renamed = doc.clone();
        renamed["spec"]["listeners"][0]["tls"] =
            json!({ "certificate_ref": "next-cert", "private_key_ref": "next-key" });
        let (cert, key) = pems(3600);
        let next =
            SecretBundle::from_entries(vec![secret("next-cert", cert), secret("next-key", key)])
                .unwrap();
        let before = leaf_der("rot-ok");
        let outcome = reloader.apply_snapshot(Trigger::Managed, &bytes(&renamed), &next);
        assert!(
            matches!(outcome, ReloadOutcome::Applied { generation: 3, .. }),
            "{outcome:?}"
        );
        assert_ne!(leaf_der("rot-ok"), before);
    }

    #[test]
    fn a_refused_bundle_keeps_the_generation_and_the_certificate() {
        let (reloader, doc) = reference_reloader("rot-refused", None);
        let before = leaf_der("rot-refused");
        let seen = |outcome: ReloadOutcome| match outcome {
            ReloadOutcome::Invalid(problems) => problems
                .iter()
                .map(|p| (p.code, p.pointer.clone()))
                .collect::<Vec<_>>(),
            other => panic!("{other:?}"),
        };
        // Expired material.
        assert_eq!(
            seen(reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &bundle_of(-60))),
            [(
                crate::tls::TLS_INVALID,
                "/spec/listeners/0/tls/certificate_ref".to_string()
            )]
        );
        // A reference the bundle lacks, and a secret nothing names.
        let (cert, _) = pems(3600);
        let only_cert = SecretBundle::from_entries(vec![secret("edge-cert", cert)]).unwrap();
        assert_eq!(
            seen(reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &only_cert)),
            [(
                gateway_config::SECRET_MISSING,
                "/spec/listeners/0/tls/private_key_ref".to_string()
            )]
        );
        let (cert, key) = pems(3600);
        let extra = SecretBundle::from_entries(vec![
            secret("edge-cert", cert),
            secret("edge-key", key),
            secret("stray", b"x".to_vec()),
        ])
        .unwrap();
        assert_eq!(
            seen(reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &extra)),
            [(
                gateway_config::SECRET_UNREFERENCED,
                "/secrets/stray".to_string()
            )]
        );
        // No bundle at all (`apply_bytes`).
        assert_eq!(
            seen(reloader.apply_bytes(Trigger::Managed, &bytes(&doc))),
            [
                (
                    gateway_config::SECRET_MISSING,
                    "/spec/listeners/0/tls/certificate_ref".to_string()
                ),
                (
                    gateway_config::SECRET_MISSING,
                    "/spec/listeners/0/tls/private_key_ref".to_string()
                ),
            ]
        );
        assert_eq!(reloader.active().generation, 1);
        assert_eq!(leaf_der("rot-refused"), before);
    }

    /// The edge certificate and key, the secret `client-ca`, and `extra`
    /// secrets nothing names. Every call makes new certificates.
    fn bundle_with_client_ca(extra: &[&str]) -> SecretBundle {
        let (cert, key) = pems(3600);
        let mut entries = vec![
            secret("edge-cert", cert),
            secret("edge-key", key),
            secret("client-ca", pems(3600).0),
        ];
        for id in extra {
            entries.push(secret(id, pems(3600).0));
        }
        SecretBundle::from_entries(entries).unwrap()
    }

    /// A reloader whose first generation serves `listener` by reference and
    /// asks for client certificates verified against the secret `client-ca`.
    fn client_ca_reloader(listener: &str, bundle: &SecretBundle) -> (Reloader, Value) {
        let mut doc = doc();
        doc["spec"]["listeners"][0]["id"] = json!(listener);
        doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] =
            json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
        doc["spec"]["listeners"][0]["client_auth"] = json!({ "ca_ref": "client-ca" });
        doc["spec"]["routes"][0]["listener_id"] = json!(listener);
        let loaded = compile(&bytes(&doc)).ok().unwrap();
        let (first, first_sha256) = (loaded.config, loaded.sha256);
        crate::tls::listener_tls_with(&first.listeners, bundle, listener_certs()).unwrap();
        let snapshot = Snapshot::prepare(first, 1).unwrap();
        let generation = Generation::new(snapshot);
        let mut parts = parts();
        parts.initial_sha256 = first_sha256;
        parts.store = Arc::new(SnapshotStore::new_shared(Arc::clone(&generation.snapshot)));
        parts.tracker = Arc::new(GenerationTracker::new(generation));
        let reloader = Reloader::new_managed(parts, Box::new(compile))
            .with_first_secrets(secrets_fingerprint(bundle));
        (reloader, doc)
    }

    #[test]
    fn a_client_ca_secret_is_a_reference_of_the_node_and_a_new_one_replaces_the_trust_bundle() {
        let (reloader, doc) = client_ca_reloader("ca-ref-ok", &bundle_with_client_ca(&[]));
        let cell = listener_certs()
            .trust_cell("ca-ref-ok")
            .expect("a trust cell for the listener");
        assert_eq!(cell.generation(), 1);
        // The secret names the CA, so the revision is accepted. Its bytes are
        // another CA, so the old one is gone and live connections verified
        // under it lose their standing.
        let outcome =
            reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &bundle_with_client_ca(&[]));
        assert!(
            matches!(outcome, ReloadOutcome::Applied { generation: 2, .. }),
            "{outcome:?}"
        );
        assert_eq!(cell.generation(), 2);
        assert_eq!(cell.current().len(), 1);
    }

    #[test]
    fn a_secret_nothing_names_and_a_client_ca_the_bundle_lacks_are_still_refused() {
        let (reloader, doc) = client_ca_reloader("ca-ref-refused", &bundle_with_client_ca(&[]));
        let cell = listener_certs().trust_cell("ca-ref-refused").unwrap();
        let seen = |outcome: ReloadOutcome| match outcome {
            ReloadOutcome::Invalid(problems) => problems
                .iter()
                .map(|p| (p.code, p.pointer.clone()))
                .collect::<Vec<_>>(),
            other => panic!("{other:?}"),
        };
        assert_eq!(
            seen(reloader.apply_snapshot(
                Trigger::Managed,
                &bytes(&doc),
                &bundle_with_client_ca(&["stray"])
            )),
            [(
                gateway_config::SECRET_UNREFERENCED,
                "/secrets/stray".to_string()
            )]
        );
        let (cert, key) = pems(3600);
        let without_ca =
            SecretBundle::from_entries(vec![secret("edge-cert", cert), secret("edge-key", key)])
                .unwrap();
        assert_eq!(
            seen(reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &without_ca)),
            [(
                gateway_config::SECRET_MISSING,
                "/spec/listeners/0/client_auth/ca_ref".to_string()
            )]
        );
        // Nothing was applied: the generation and the trust bundle stay.
        assert_eq!(reloader.active().generation, 1);
        assert_eq!(cell.generation(), 1);
    }

    #[test]
    fn a_generation_that_is_not_published_does_not_rotate_the_certificate() {
        let failing: Box<PrepareFn> =
            Box::new(|_, _, _, _| Err(Problem::new("PLUGIN_UNAVAILABLE", "/spec", "refused")));
        let (reloader, doc) = reference_reloader("rot-unpublished", Some(failing));
        let before = leaf_der("rot-unpublished");
        let outcome = reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &bundle_of(3600));
        assert!(matches!(outcome, ReloadOutcome::Invalid(_)), "{outcome:?}");
        assert_eq!(reloader.active().generation, 1);
        assert_eq!(leaf_der("rot-unpublished"), before);
    }

    #[test]
    fn switching_between_files_and_references_needs_a_restart_and_rotates_nothing() {
        let (reloader, doc) = reference_reloader("rot-switch", None);
        let before = leaf_der("rot-switch");
        let mut files = doc.clone();
        files["spec"]["listeners"][0]["tls"] =
            json!({ "certificate_file": "/a.pem", "private_key_file": "/a.key" });
        let outcome =
            reloader.apply_snapshot(Trigger::Managed, &bytes(&files), &SecretBundle::empty());
        match outcome {
            ReloadOutcome::RestartRequired(problems) => {
                assert_eq!(problems[0].pointer, "/spec/listeners/0/tls");
            }
            other => panic!("{other:?}"),
        }
        assert_eq!(leaf_der("rot-switch"), before);
    }

    /// Accepts a connection, finishes its TLS handshake (done by the
    /// listener before the app sees the stream) and drops it.
    struct HandshakeOnly;

    #[async_trait::async_trait]
    impl pingora::apps::ServerApp for HandshakeOnly {
        async fn process_new(
            self: &Arc<Self>,
            _session: pingora::protocols::Stream,
            _shutdown: &pingora::server::ShutdownWatch,
        ) -> Option<pingora::protocols::Stream> {
            None
        }
    }

    /// The DER of the certificate a fresh client is served by `address`, from
    /// one new full handshake (no session offered). Retries while the
    /// listener starts.
    async fn served_der(address: &str) -> Vec<u8> {
        use openssl::ssl::{Ssl, SslContext, SslMethod};
        let context = SslContext::builder(SslMethod::tls()).unwrap().build();
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if let Ok(tcp) = tokio::net::TcpStream::connect(address).await {
                let mut stream =
                    pingora::protocols::tls::SslStream::new(Ssl::new(&context).unwrap(), tcp)
                        .unwrap();
                if stream.connect().await.is_ok() {
                    return stream
                        .ssl()
                        .peer_certificate()
                        .expect("the server presents a certificate")
                        .to_der()
                        .unwrap();
                }
            }
            assert!(
                Instant::now() < deadline,
                "the listener never served a handshake"
            );
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    fn free_address() -> String {
        let socket = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        socket.local_addr().unwrap().to_string()
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn the_listener_serves_the_certificate_of_the_snapshot_applied_last() {
        use pingora::services::Service as _;
        use pingora::services::listening::Service;
        // The first generation's settings, as `prepare_first` builds them.
        let key = new_key();
        let key_pem = key.private_key_to_pem_pkcs8().unwrap();
        let (old_pem, new_pem) = (cert_pem(&key, 3600), cert_pem(&key, 7200));
        let bundle = |cert: &[u8]| {
            SecretBundle::from_entries(vec![
                secret("edge-cert", cert.to_vec()),
                secret("edge-key", key_pem.clone()),
            ])
            .unwrap()
        };
        let address = free_address();
        let (reloader, doc, settings) =
            reference_parts("rot-socket", None, &address, &bundle(&old_pem));
        // A real listener on a real socket, with exactly these settings.
        let mut listeners = pingora::listeners::Listeners::new();
        listeners.add_tls_with_settings(
            &address,
            None,
            settings.into_iter().next().unwrap().unwrap(),
        );
        let mut service = Service::with_listeners("rot-socket".into(), listeners, HandshakeOnly);
        let (stop, watch) = tokio::sync::watch::channel(false);
        let server = tokio::spawn(async move { service.start_service(None, watch, 1).await });

        let der = |pem: &[u8]| {
            openssl::x509::X509::from_pem(pem)
                .unwrap()
                .to_der()
                .unwrap()
        };
        assert!(
            served_der(&address).await == der(&old_pem),
            "the first generation serves the first certificate"
        );

        // A snapshot that changes only the certificate secret.
        let outcome = reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &bundle(&new_pem));
        assert!(
            matches!(
                outcome,
                ReloadOutcome::Applied {
                    generation: 2,
                    changed: true,
                    ..
                }
            ),
            "{outcome:?}"
        );
        assert!(
            served_der(&address).await == der(&new_pem),
            "a new full handshake serves the new certificate"
        );

        // A refused snapshot keeps serving the one that was applied.
        let expired = bundle(&cert_pem(&key, -60));
        assert!(matches!(
            reloader.apply_snapshot(Trigger::Managed, &bytes(&doc), &expired),
            ReloadOutcome::Invalid(_)
        ));
        assert!(
            served_der(&address).await == der(&new_pem),
            "a refused snapshot keeps the applied certificate"
        );

        stop.send(true).unwrap();
        let _ = tokio::time::timeout(Duration::from_secs(5), server).await;
    }

    #[test]
    fn a_fingerprint_never_prints_a_digest() {
        let bundle = SecretBundle::from_entries(vec![gateway_config::SecretEntry {
            id: "edge-cert".into(),
            version: "1".into(),
            media_type: "application/x-pem-file".into(),
            sha256: [0xab; 32],
            value: gateway_config::Secret::new(b"fake".to_vec()),
        }])
        .unwrap();
        let printed = format!("{:?}", secrets_fingerprint(&bundle));
        assert_eq!(printed, "SecretsFingerprint(1 secrets)");
    }

    #[test]
    fn a_snapshot_that_changes_only_a_secret_reports_a_change() {
        let key = new_key();
        let key_pem = key.private_key_to_pem_pkcs8().unwrap();
        let bundle = |cert: &[u8], version: &str| {
            let mut cert = secret("edge-cert", cert.to_vec());
            cert.version = version.into();
            SecretBundle::from_entries(vec![cert, secret("edge-key", key_pem.clone())]).unwrap()
        };
        let (first, second) = (cert_pem(&key, 3600), cert_pem(&key, 7200));
        let (reloader, doc, _settings) =
            reference_parts("rot-changed", None, "127.0.0.1:8080", &bundle(&first, "1"));
        let changed = |outcome: ReloadOutcome| match outcome {
            ReloadOutcome::Applied { changed, .. } => changed,
            other => panic!("{other:?}"),
        };
        // The first bundle again, with the same document: nothing changed.
        assert!(!changed(reloader.apply_snapshot(
            Trigger::Managed,
            &bytes(&doc),
            &bundle(&first, "1")
        )));
        // The same document with another certificate secret: a change.
        assert!(changed(reloader.apply_snapshot(
            Trigger::Managed,
            &bytes(&doc),
            &bundle(&second, "2")
        )));
        assert!(!changed(reloader.apply_snapshot(
            Trigger::Managed,
            &bytes(&doc),
            &bundle(&second, "2")
        )));
    }
}
