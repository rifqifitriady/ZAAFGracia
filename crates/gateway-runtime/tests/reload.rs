use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use gateway_config::{CompileContext, CompiledConfig, Problem, compile_config, parse_config};
use gateway_runtime::{
    Generation, GenerationTracker, Loaded, NoTelemetry, Prepared, ReloadOutcome, Reloader,
    ReloaderParts, Snapshot, SnapshotStore, Trigger, prepare_generation,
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
}

fn fixture_with(prepare: Box<gateway_runtime::PrepareFn>, timeout: Duration) -> Fixture {
    let first = Generation::new(Snapshot::prepare(compile(&doc()), 1).unwrap());
    let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
    let tracker = Arc::new(GenerationTracker::new(first));
    let next: Arc<Mutex<Result<Value, Vec<Problem>>>> = Arc::new(Mutex::new(Ok(doc())));
    let source = Arc::clone(&next);
    let ready = Arc::new(AtomicBool::new(true));
    let shutting_down = Arc::new(AtomicBool::new(false));
    let reloader = Arc::new(Reloader::new(ReloaderParts {
        path: PathBuf::from("/nonexistent/gateway.json"),
        loader: Box::new(move |_path: &Path| {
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
        telemetry: Arc::new(NoTelemetry),
        ready: Arc::clone(&ready),
        shutting_down: Arc::clone(&shutting_down),
        initial_sha256: "initial".into(),
    }));
    Fixture {
        reloader,
        store,
        next,
        ready,
        shutting_down,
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
    release_tx.send(()).unwrap();
    assert_eq!(first.join().unwrap().result(), "ok");
    assert_eq!(waiting.join().unwrap().result(), "ok");
    assert_eq!(f.store.load().generation(), 3);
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
