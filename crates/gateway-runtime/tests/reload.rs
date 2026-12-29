use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use gateway_config::{CompileContext, CompiledConfig, Problem, compile_config, parse_config};
use gateway_runtime::{
    Cause, Generation, GenerationTracker, HealthProbes, JwksRefreshers, Loaded, NoTelemetry,
    PassiveOutcome, Prepared, ReloadOutcome, Reloader, ReloaderParts, Snapshot, SnapshotStore,
    Telemetry, Trigger, prepare_generation,
};
use serde_json::{Value, json};

fn doc() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

/// A reloader whose loader returns whatever `next` holds.
struct Fixture {
    reloader: Arc<Reloader>,
    store: Arc<SnapshotStore>,
    next: Arc<Mutex<Result<Value, Vec<Problem>>>>,
    ready: Arc<AtomicBool>,
    shutting_down: Arc<AtomicBool>,
    /// How many times the loader ran, i.e. how many reloads got past the gate.
    loads: Arc<AtomicUsize>,
    health: Arc<HealthProbes>,
}

fn fixture_with(prepare: Box<gateway_runtime::PrepareFn>, timeout: Duration) -> Fixture {
    fixture_full(prepare, timeout, |_| Arc::new(NoTelemetry))
}

/// `telemetry` receives the shutdown flag so a hook can raise it mid-reload.
fn fixture_full(
    prepare: Box<gateway_runtime::PrepareFn>,
    timeout: Duration,
    telemetry: impl FnOnce(&Arc<AtomicBool>) -> Arc<dyn Telemetry>,
) -> Fixture {
    let first = Generation::new(Snapshot::prepare(compile(&doc()), 1).unwrap());
    let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
    let tracker = Arc::new(GenerationTracker::new(first));
    let next: Arc<Mutex<Result<Value, Vec<Problem>>>> = Arc::new(Mutex::new(Ok(doc())));
    let source = Arc::clone(&next);
    let ready = Arc::new(AtomicBool::new(true));
    let shutting_down = Arc::new(AtomicBool::new(false));
    let loads = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&loads);
    let telemetry = telemetry(&shutting_down);
    let health = HealthProbes::start(Arc::new(NoTelemetry)).unwrap();
    let reloader = Arc::new(Reloader::new(ReloaderParts {
        path: PathBuf::from("/nonexistent/gateway.json"),
        loader: Box::new(move |_path: &Path| {
            counter.fetch_add(1, Ordering::SeqCst);
            let doc = source.lock().unwrap().clone()?;
            let sha256 = format!("{:x}", doc.to_string().len());
            Ok(Loaded {
                config: compile(&doc),
                sha256,
            })
        }),
        prepare,
        prepare_timeout: timeout,
        store: Arc::clone(&store),
        tracker,
        telemetry,
        ready: Arc::clone(&ready),
        shutting_down: Arc::clone(&shutting_down),
        initial_sha256: "initial".into(),
        jwks: JwksRefreshers::start().unwrap(),
        health: Arc::clone(&health),
    }));
    Fixture {
        reloader,
        store,
        next,
        ready,
        shutting_down,
        loads,
        health,
    }
}

fn fixture() -> Fixture {
    fixture_with(Box::new(prepare_generation), Duration::from_secs(30))
}

#[test]
fn a_valid_reload_publishes_the_next_generation() {
    let f = fixture();
    let mut changed = doc();
    changed["spec"]["limits"]["max_in_flight"] = json!(5);
    *f.next.lock().unwrap() = Ok(changed);
    match f.reloader.reload(Trigger::Admin, false) {
        ReloadOutcome::Applied {
            generation,
            previous,
            changed,
            ..
        } => {
            assert_eq!((generation, previous, changed), (2, 1, true));
        }
        other => panic!("unexpected {other:?}"),
    }
    assert_eq!(f.store.load().generation(), 2);
    assert_eq!(f.store.load().config().native.spec.limits.max_in_flight, 5);
    let last = f.reloader.last().unwrap();
    assert_eq!((last.result, last.trigger), ("ok", Trigger::Admin));
    assert_eq!(f.reloader.active().generation, 2);
}

#[test]
fn invalid_and_restart_required_reloads_keep_the_active_generation() {
    let f = fixture();
    *f.next.lock().unwrap() = Err(vec![Problem::new("INVALID_VALUE", "/spec/x", "bad")]);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "invalid");
    let mut moved = doc();
    moved["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18099");
    *f.next.lock().unwrap() = Ok(moved);
    let outcome = f.reloader.reload(Trigger::Signal, false);
    assert_eq!(outcome.result(), "restart_required");
    assert_eq!(outcome.problems()[0].pointer, "/spec/listeners/0/address");
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn a_reload_that_binds_an_unreachable_plugin_server_is_invalid_and_keeps_the_generation() {
    let f = fixture();
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-python.json"
    );
    let mut python: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    // A directory that is never created, at the filesystem root, so a plugin
    // server running on the host cannot answer.
    python["spec"]["plugin_servers"][0]["socket_path"] =
        json!("/nonexistent-zaaf-plugin-dir/enrich.sock");
    *f.next.lock().unwrap() = Ok(python);
    let outcome = f.reloader.reload(Trigger::Admin, false);
    assert_eq!(outcome.result(), "invalid");
    let problems: Vec<(&str, &str)> = outcome
        .problems()
        .iter()
        .map(|p| (p.code, p.pointer.as_str()))
        .collect();
    // D7: the handshake finds no socket at the configured path.
    assert_eq!(
        problems,
        [("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")]
    );
    // The old configuration stays live and the failure is reported.
    assert_eq!(f.store.load().generation(), 1);
    assert_eq!(f.reloader.active().generation, 1);
    assert_eq!(f.reloader.active().config_sha256, "initial");
    let last = f.reloader.last().unwrap();
    assert_eq!((last.result, last.trigger), ("invalid", Trigger::Admin));
}

#[test]
fn reloads_are_refused_before_ready_and_while_shutting_down() {
    let f = fixture();
    f.ready.store(false, std::sync::atomic::Ordering::SeqCst);
    assert_eq!(
        f.reloader.reload(Trigger::Admin, false).result(),
        "not_ready"
    );
    f.ready.store(true, std::sync::atomic::Ordering::SeqCst);
    f.shutting_down
        .store(true, std::sync::atomic::Ordering::SeqCst);
    assert_eq!(
        f.reloader.reload(Trigger::Admin, false).result(),
        "shutting_down"
    );
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn a_concurrent_admin_reload_is_busy_and_a_waiting_one_runs_after() {
    let (entered_tx, entered_rx) = mpsc::channel::<()>();
    let (release_tx, release_rx) = mpsc::channel::<()>();
    let release_rx = Arc::new(Mutex::new(release_rx));
    let gate = Mutex::new(Some(entered_tx));
    let f = fixture_with(
        Box::new(
            move |config: CompiledConfig, generation: u64, dir: &Path, previous: &Arc<Snapshot>| {
                if let Some(tx) = gate.lock().unwrap().take() {
                    tx.send(()).unwrap();
                    release_rx.lock().unwrap().recv().unwrap();
                }
                prepare_generation(config, generation, dir, previous)
            },
        ),
        Duration::from_secs(30),
    );
    let first = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Admin, false))
    };
    entered_rx.recv_timeout(Duration::from_secs(10)).unwrap();
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "busy");
    let waiting = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Signal, true))
    };
    // The waiter must stay blocked on the lock while the first reload runs:
    // a `wait` that gave up (try_lock) would finish at once as `busy`, and one
    // that ignored the lock would load the file a second time.
    let blocked_until = Instant::now() + Duration::from_millis(500);
    while Instant::now() < blocked_until {
        assert!(!waiting.is_finished(), "the waiting reload did not wait");
        assert_eq!(f.loads.load(Ordering::SeqCst), 1, "it ran concurrently");
        std::thread::sleep(Duration::from_millis(10));
    }
    release_tx.send(()).unwrap();
    assert_eq!(first.join().unwrap().result(), "ok");
    assert_eq!(waiting.join().unwrap().result(), "ok");
    assert_eq!(f.store.load().generation(), 3);
    assert_eq!(f.loads.load(Ordering::SeqCst), 2);
}

/// A prepare that blocks (once) until `release` is sent, after announcing
/// itself on `entered`.
fn gated_prepare() -> (
    Box<gateway_runtime::PrepareFn>,
    mpsc::Receiver<()>,
    mpsc::Sender<()>,
) {
    let (entered_tx, entered_rx) = mpsc::channel::<()>();
    let (release_tx, release_rx) = mpsc::channel::<()>();
    let release_rx = Arc::new(Mutex::new(release_rx));
    let gate = Mutex::new(Some(entered_tx));
    let prepare = Box::new(
        move |config: CompiledConfig, generation: u64, dir: &Path, previous: &Arc<Snapshot>| {
            if let Some(tx) = gate.lock().unwrap().take() {
                tx.send(()).unwrap();
                let _ = release_rx.lock().unwrap().recv();
            }
            prepare_generation(config, generation, dir, previous)
        },
    );
    (prepare, entered_rx, release_tx)
}

/// Reloads until the result is not `busy`, for at most 10 s.
fn reload_when_free(reloader: &Reloader) -> ReloadOutcome {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let outcome = reloader.reload(Trigger::Admin, false);
        if outcome.result() != "busy" || Instant::now() >= deadline {
            return outcome;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[test]
fn a_timed_out_prepare_blocks_reloads_until_it_finishes() {
    let (prepare, entered, release) = gated_prepare();
    // The gate makes the first timeout deterministic whatever the deadline is;
    // the deadline also applies to the real prepares that follow the release,
    // so it must stay far above a debug-build prepare on a loaded host.
    let f = fixture_with(prepare, Duration::from_secs(1));
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "timeout");
    entered.recv_timeout(Duration::from_secs(10)).unwrap();
    // The stuck prepare is still alive: no second one may start beside it.
    let loads = f.loads.load(Ordering::SeqCst);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "busy");
    assert_eq!(f.reloader.reload(Trigger::Signal, true).result(), "busy");
    assert_eq!(f.loads.load(Ordering::SeqCst), loads, "nothing was loaded");
    assert_eq!(f.store.load().generation(), 1);
    // Busy is not a reload that ran: the last report is still the timeout.
    assert_eq!(f.reloader.last().unwrap().result, "timeout");

    release.send(()).unwrap();
    match reload_when_free(&f.reloader) {
        ReloadOutcome::Applied {
            generation,
            previous,
            ..
        } => assert_eq!((generation, previous), (2, 1)),
        other => panic!("unexpected {other:?}"),
    }
    assert_eq!(f.store.load().generation(), 2);
    // The finished prepare no longer holds the old generation.
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    assert_eq!(f.store.load().generation(), 3);
}

#[test]
fn a_waiting_reload_is_refused_once_shutdown_started() {
    let (prepare, entered, release) = gated_prepare();
    let f = fixture_with(prepare, Duration::from_secs(30));
    let first = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Admin, false))
    };
    entered.recv_timeout(Duration::from_secs(10)).unwrap();
    let waiting = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Signal, true))
    };
    let blocked_until = Instant::now() + Duration::from_millis(300);
    while Instant::now() < blocked_until {
        assert!(!waiting.is_finished(), "the waiting reload did not wait");
        std::thread::sleep(Duration::from_millis(10));
    }
    // SIGTERM arrives while one reload runs and another is queued.
    f.shutting_down.store(true, Ordering::SeqCst);
    release.send(()).unwrap();
    assert_eq!(first.join().unwrap().result(), "shutting_down");
    assert_eq!(waiting.join().unwrap().result(), "shutting_down");
    assert_eq!(f.store.load().generation(), 1, "nothing was published");
    assert_eq!(f.loads.load(Ordering::SeqCst), 1, "the waiter never loaded");
}

/// Raises the shutdown flag as soon as a reload has published.
struct ShutdownAfterPublish(Arc<AtomicBool>);

impl Telemetry for ShutdownAfterPublish {
    fn config_published(&self, _config: &CompiledConfig) {
        self.0.store(true, Ordering::SeqCst);
    }
}

#[test]
fn a_reload_queued_behind_a_publish_does_not_start_once_shutdown_began() {
    let (prepare, entered, release) = gated_prepare();
    let f = fixture_full(prepare, Duration::from_secs(30), |flag| {
        Arc::new(ShutdownAfterPublish(Arc::clone(flag)))
    });
    let first = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Admin, false))
    };
    entered.recv_timeout(Duration::from_secs(10)).unwrap();
    let waiting = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Signal, true))
    };
    let blocked_until = Instant::now() + Duration::from_millis(300);
    while Instant::now() < blocked_until {
        assert!(!waiting.is_finished(), "the waiting reload did not wait");
        std::thread::sleep(Duration::from_millis(10));
    }
    release.send(()).unwrap();
    // The first reload publishes and the flag flips before it lets go of the
    // lock; the waiter must notice once it gets the lock.
    assert_eq!(first.join().unwrap().result(), "ok");
    assert_eq!(waiting.join().unwrap().result(), "shutting_down");
    assert_eq!(f.store.load().generation(), 2);
    assert_eq!(f.loads.load(Ordering::SeqCst), 1, "the waiter never loaded");
}

#[test]
fn a_busy_reload_is_not_recorded_as_the_last_reload() {
    let (prepare, entered, release) = gated_prepare();
    let f = fixture_with(prepare, Duration::from_secs(30));
    let first = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Admin, false))
    };
    entered.recv_timeout(Duration::from_secs(10)).unwrap();
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "busy");
    assert!(f.reloader.last().is_none());
    release.send(()).unwrap();
    assert_eq!(first.join().unwrap().result(), "ok");
    assert_eq!(f.reloader.last().unwrap().result, "ok");
}

#[test]
fn a_prepare_that_returns_a_problem_is_invalid_and_keeps_the_generation() {
    let f = fixture_with(
        Box::new(
            |_: CompiledConfig, _: u64, _: &Path, _: &Arc<Snapshot>| -> Result<Prepared, Problem> {
                Err(Problem::new("PLUGIN_UNREADABLE", "/spec/plugins/0", "no"))
            },
        ),
        Duration::from_secs(5),
    );
    let outcome = f.reloader.reload(Trigger::Admin, false);
    assert_eq!(outcome.result(), "invalid");
    assert_eq!(outcome.problems()[0].pointer, "/spec/plugins/0");
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn a_prepare_past_the_deadline_times_out_and_keeps_the_generation() {
    let f = fixture_with(
        Box::new(
            |config: CompiledConfig, generation: u64, dir: &Path, previous: &Arc<Snapshot>| {
                std::thread::sleep(Duration::from_secs(2));
                prepare_generation(config, generation, dir, previous)
            },
        ),
        Duration::from_millis(100),
    );
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "timeout");
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn a_panicking_prepare_is_internal_and_keeps_the_generation() {
    let f = fixture_with(
        Box::new(
            |_: CompiledConfig, _: u64, _: &Path, _: &Arc<Snapshot>| -> Result<Prepared, Problem> {
                panic!("prepare exploded")
            },
        ),
        Duration::from_secs(5),
    );
    assert_eq!(
        f.reloader.reload(Trigger::Admin, false).result(),
        "internal"
    );
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn an_identical_file_publishes_a_new_generation_marked_unchanged() {
    let f = fixture();
    let first = f.reloader.reload(Trigger::Admin, false);
    assert!(matches!(
        first,
        ReloadOutcome::Applied { changed: true, .. }
    ));
    let second = f.reloader.reload(Trigger::Admin, false);
    assert!(matches!(
        second,
        ReloadOutcome::Applied {
            generation: 3,
            changed: false,
            ..
        }
    ));
}

/// `doc()` with a client-IP rate limit `ip` (burst `burst`) bound to the route.
fn doc_with_limit(burst: u64) -> Value {
    let mut doc = doc();
    doc["spec"]["policies"] = json!([{
        "id": "ip", "kind": "local_rate_limit", "rate_per_second": 1,
        "burst": burst, "key": "client_ip"
    }]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["ip"]);
    doc
}

/// Records every `state_reset` the reloader reports.
#[derive(Default)]
struct ResetLog(Mutex<Vec<(String, String)>>);

impl Telemetry for ResetLog {
    fn state_reset(&self, kind: &'static str, id: &str) {
        self.0
            .lock()
            .unwrap()
            .push((kind.to_string(), id.to_string()));
    }
}

/// Spends one request of policy `ip` on the active snapshot.
fn spend(snapshot: &Snapshot) -> bool {
    use gateway_policy::{Now, RequestFacts};
    snapshot
        .policies()
        .evaluate(
            &["ip".to_string()],
            RequestFacts {
                authorization: &[],
                client_ip: Some("10.0.0.9".parse().unwrap()),
                client_cert: None,
            },
            Now::current(),
        )
        .is_ok()
}

#[test]
fn a_reload_keeps_the_rate_limit_bucket_of_an_unchanged_policy_and_resets_a_changed_one() {
    let log = Arc::new(ResetLog::default());
    let sink = Arc::clone(&log);
    let f = fixture_full(
        Box::new(prepare_generation),
        Duration::from_secs(30),
        move |_| sink,
    );
    // Generation 1 is built from `doc()`; move to a config that has the limit.
    *f.next.lock().unwrap() = Ok(doc_with_limit(1));
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    let before = f.store.load();
    assert!(spend(&before), "burst of 1: the first request passes");
    assert!(!spend(&before), "and the bucket is now empty");
    let fingerprint = before.policies().fingerprint("ip");
    assert!(fingerprint.is_some());

    // Unchanged policy: applied, same fingerprint, same (empty) bucket.
    match f.reloader.reload(Trigger::Admin, false) {
        ReloadOutcome::Applied { generation, .. } => assert_eq!(generation, 3),
        other => panic!("unexpected {other:?}"),
    }
    let kept = f.store.load();
    assert_eq!(kept.policies().fingerprint("ip"), fingerprint);
    assert!(!spend(&kept), "the bucket survived the reload");
    assert!(log.0.lock().unwrap().is_empty(), "no state was reset");

    // Changed burst: applied, new fingerprint, fresh bucket, one reset.
    *f.next.lock().unwrap() = Ok(doc_with_limit(2));
    match f.reloader.reload(Trigger::Admin, false) {
        ReloadOutcome::Applied { generation, .. } => assert_eq!(generation, 4),
        other => panic!("unexpected {other:?}"),
    }
    let fresh = f.store.load();
    assert_ne!(fresh.policies().fingerprint("ip"), fingerprint);
    assert!(spend(&fresh), "a changed policy starts with a full bucket");
    assert_eq!(
        *log.0.lock().unwrap(),
        [("rate_limit".to_string(), "ip".to_string())]
    );
}

/// `doc()` with one Lua plugin bound to the route; `threads` sizes the
/// executor and `root` holds bundle `tagger`.
fn doc_with_plugin(root: &Path, threads: u64) -> Value {
    let mut doc = doc();
    doc["spec"]["plugin_root"] = json!(root);
    doc["spec"]["lua_executor"] =
        json!({"threads": threads, "queue_capacity": 16, "queue_timeout_ms": 1000});
    doc["spec"]["plugins"] = json!([{"id": "p", "bundle": "tagger", "config": {}}]);
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["p"]);
    doc
}

/// A private temp directory per test: pid, test name and a process-wide
/// counter, so two tests (or two runs) never share a plugin root.
fn unique_root(test: &str) -> PathBuf {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    std::env::temp_dir().join(format!(
        "gw-reload-{test}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ))
}

fn write_tagger(root: &Path, tag: &str) {
    let dir = root.join("tagger");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(
        dir.join("manifest.json"),
        json!({
            "id": "tagger", "version": "0.1.0", "sdk_version": "gateway.lua/v1",
            "entrypoint": "plugin.lua", "hooks": ["before_upstream"],
            "capabilities": ["request.headers.write"],
            "limits": {"max_instructions": 100000, "max_memory_bytes": 8388608,
                       "max_execution_ms": 10},
            "config_schema": {"type": "object"}
        })
        .to_string(),
    )
    .unwrap();
    std::fs::write(
        dir.join("plugin.lua"),
        format!(
            "return {{ before_upstream = function() return {{ request_header_mutations = \
             {{ {{ op = 'set', name = 'x-tag', values = {{ '{tag}' }} }} }} }} end }}"
        ),
    )
    .unwrap();
}

#[test]
fn a_reload_shares_the_lua_executor_until_its_bundles_or_sizing_change() {
    let root = unique_root("shares-executor");
    write_tagger(&root, "v1");
    let log = Arc::new(ResetLog::default());
    let sink = Arc::clone(&log);
    let f = fixture_full(
        Box::new(prepare_generation),
        Duration::from_secs(30),
        move |_| sink,
    );
    let applied = |f: &Fixture| match f.reloader.reload(Trigger::Admin, false) {
        ReloadOutcome::Applied { .. } => f.store.load(),
        other => panic!("unexpected {other:?}"),
    };
    // Generation 1 binds no plugin: the first plugin set replaces nothing.
    *f.next.lock().unwrap() = Ok(doc_with_plugin(&root, 2));
    let first = applied(&f);
    assert!(
        log.0.lock().unwrap().is_empty(),
        "a first executor is no reset"
    );

    // Same bundles and sizing: the very same executor, no reset.
    let same = applied(&f);
    assert!(
        same.plugins()
            .unwrap()
            .shares_executor_with(first.plugins().unwrap())
    );
    assert!(log.0.lock().unwrap().is_empty(), "nothing was reset");

    // Same sizing, changed script: a new executor and one reset.
    write_tagger(&root, "v2");
    let rewritten = applied(&f);
    assert!(
        !rewritten
            .plugins()
            .unwrap()
            .shares_executor_with(same.plugins().unwrap())
    );
    // Changed sizing: another new executor and a second reset.
    *f.next.lock().unwrap() = Ok(doc_with_plugin(&root, 3));
    let resized = applied(&f);
    assert!(
        !resized
            .plugins()
            .unwrap()
            .shares_executor_with(rewritten.plugins().unwrap())
    );
    // Dropping the plugin binding retires the executor: a third reset.
    *f.next.lock().unwrap() = Ok(doc());
    let unbound = applied(&f);
    assert!(unbound.plugins().is_none());

    let expected = ("lua_pool".to_string(), "lua_executor".to_string());
    assert_eq!(
        *log.0.lock().unwrap(),
        [expected.clone(), expected.clone(), expected]
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A telemetry whose post-publish hooks and result hook all panic.
struct PanickingTelemetry;

impl Telemetry for PanickingTelemetry {
    fn reload_result(&self, _result: &'static str) {
        panic!("reload_result exploded")
    }
    fn state_reset(&self, _kind: &'static str, _id: &str) {
        panic!("state_reset exploded")
    }
    fn config_published(&self, _config: &CompiledConfig) {
        panic!("config_published exploded")
    }
    fn retained_generations(&self, _count: u64) {
        panic!("retained_generations exploded")
    }
}

#[test]
fn panicking_telemetry_hooks_do_not_stop_a_reload_or_the_next_one() {
    let f = fixture_full(
        Box::new(prepare_generation),
        Duration::from_secs(30),
        |_| Arc::new(PanickingTelemetry),
    );
    // The generation is published before the hooks run, so it is applied.
    assert_eq!(f.reloader.reload(Trigger::Signal, true).result(), "ok");
    assert_eq!(f.store.load().generation(), 2);
    assert_eq!(f.reloader.last().unwrap().result, "ok");
    // The reload lock is free and the next reload runs.
    assert_eq!(f.reloader.reload(Trigger::Signal, true).result(), "ok");
    assert_eq!(f.store.load().generation(), 3);
    // A reload that resets state (a changed rate limit) calls the panicking
    // `state_reset` hook: still applied, and the next reload still runs.
    *f.next.lock().unwrap() = Ok(doc_with_limit(1));
    assert_eq!(f.reloader.reload(Trigger::Signal, true).result(), "ok");
    *f.next.lock().unwrap() = Ok(doc_with_limit(2));
    assert_eq!(f.reloader.reload(Trigger::Signal, true).result(), "ok");
    assert_eq!(f.store.load().generation(), 5);
    assert_eq!(f.reloader.reload(Trigger::Signal, true).result(), "ok");
    assert_eq!(f.store.load().generation(), 6);
}

#[test]
fn a_panic_outside_prepare_is_internal_and_the_next_reload_runs() {
    // A reloader whose loader panics on its first call.
    let armed = Arc::new(AtomicBool::new(true));
    let first = Generation::new(Snapshot::prepare(compile(&doc()), 1).unwrap());
    let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
    let tracker = Arc::new(GenerationTracker::new(first));
    let reloader = Reloader::new(ReloaderParts {
        path: PathBuf::from("/nonexistent/gateway.json"),
        loader: Box::new(move |_path: &Path| {
            if armed.swap(false, Ordering::SeqCst) {
                panic!("loader exploded");
            }
            Ok(Loaded {
                config: compile(&doc()),
                sha256: "x".into(),
            })
        }),
        prepare: Box::new(prepare_generation),
        prepare_timeout: Duration::from_secs(30),
        store: Arc::clone(&store),
        tracker,
        telemetry: Arc::new(NoTelemetry),
        ready: Arc::new(AtomicBool::new(true)),
        shutting_down: Arc::new(AtomicBool::new(false)),
        initial_sha256: "initial".into(),
        jwks: JwksRefreshers::start().unwrap(),
        health: HealthProbes::start(Arc::new(NoTelemetry)).unwrap(),
    });
    assert_eq!(reloader.reload(Trigger::Signal, true).result(), "internal");
    assert_eq!(reloader.last().unwrap().result, "internal");
    assert_eq!(store.load().generation(), 1);
    assert_eq!(reloader.reload(Trigger::Signal, true).result(), "ok");
    assert_eq!(store.load().generation(), 2);
}

/// `doc()` with passive health on its backend; `ejection_ms` tells the
/// versions apart.
fn doc_with_health(ejection_ms: u64) -> Value {
    let mut doc = doc();
    doc["spec"]["backends"][0]["health"] =
        json!({ "passive": { "consecutive_failures": 1, "ejection_ms": ejection_ms } });
    doc
}

#[test]
fn a_reload_keeps_endpoint_health_unless_the_health_block_changed() {
    let log = Arc::new(ResetLog::default());
    let sink = Arc::clone(&log);
    let f = fixture_full(
        Box::new(prepare_generation),
        Duration::from_secs(30),
        move |_| sink,
    );
    *f.next.lock().unwrap() = Ok(doc_with_health(60_000));
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    assert!(
        log.0.lock().unwrap().is_empty(),
        "gaining health is not a reset"
    );
    let state = Arc::clone(&f.store.load().health().backend(0).unwrap().states()[0]);
    assert!(
        state
            .record_passive(
                PassiveOutcome::Failure(Cause::Connect),
                None,
                Instant::now()
            )
            .is_some()
    );

    // Same health block, another route path: the ejection is carried over.
    let mut moved = doc_with_health(60_000);
    moved["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
    *f.next.lock().unwrap() = Ok(moved);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    let kept = f.store.load();
    assert!(Arc::ptr_eq(
        &state,
        &kept.health().backend(0).unwrap().states()[0]
    ));
    assert!(log.0.lock().unwrap().is_empty());

    // A changed passive block resets the endpoint, with one state_reset.
    *f.next.lock().unwrap() = Ok(doc_with_health(59_000));
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    let fresh = f.store.load();
    assert!(!Arc::ptr_eq(
        &state,
        &fresh.health().backend(0).unwrap().states()[0]
    ));
    assert_eq!(
        fresh
            .health()
            .backend(0)
            .unwrap()
            .status(Instant::now())
            .healthy,
        1
    );
    assert_eq!(
        *log.0.lock().unwrap(),
        [("upstream_health".to_string(), "echo".to_string())]
    );
}

fn wait_until(mut done: impl FnMut() -> bool) -> bool {
    let deadline = Instant::now() + Duration::from_secs(10);
    while !done() {
        if Instant::now() >= deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    true
}

/// `doc()` with active TCP probes on its backend (nothing listens on
/// 127.0.0.1:9000; a slow interval keeps the probes quiet).
fn doc_with_active_health() -> Value {
    let mut doc = doc();
    doc["spec"]["backends"][0]["health"] =
        json!({ "active": { "interval_ms": 300000, "timeout_ms": 100 } });
    doc
}

#[test]
fn probes_start_only_for_a_published_generation_and_end_with_the_last_holder() {
    let f = fixture();
    assert_eq!(f.health.live(), 0);
    *f.next.lock().unwrap() = Ok(doc_with_active_health());
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    assert!(wait_until(|| f.health.live() == 1));
    // A reload that keeps the endpoint's key keeps its one task.
    let mut moved = doc_with_active_health();
    moved["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
    *f.next.lock().unwrap() = Ok(moved);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    std::thread::sleep(Duration::from_millis(200));
    assert_eq!(f.health.live(), 1);
    // Without health: the task ends once no held generation has the state.
    *f.next.lock().unwrap() = Ok(doc());
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    assert_eq!(f.health.live(), 1, "retired generations still hold it");
    drop(f.reloader.tracker().sweep());
    assert!(wait_until(|| f.health.live() == 0));
}

#[test]
fn a_candidate_refused_after_prepare_never_probes() {
    let f = fixture_with(
        Box::new(
            |config: CompiledConfig, generation: u64, dir: &Path, previous: &Arc<Snapshot>| {
                // Prepared (health state built), then refused: dropped unpublished.
                drop(prepare_generation(config, generation, dir, previous)?);
                Err(Problem::new("STAGED", "", "refused after prepare"))
            },
        ),
        Duration::from_secs(30),
    );
    *f.next.lock().unwrap() = Ok(doc_with_active_health());
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "invalid");
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(f.health.live(), 0);
}
