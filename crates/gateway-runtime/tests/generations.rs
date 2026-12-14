use std::collections::{BTreeSet, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{
    DRAIN_GRACE, Drain, Generation, GenerationTracker, Lifecycle, RETAINED_LIMIT, Snapshot,
    Telemetry, spawn_janitor,
};
use serde_json::Value;

fn compile() -> CompiledConfig {
    compile_doc(&minimal())
}

fn minimal() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile_doc(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

/// Generation `n` whose only route and backend are `route-n` and `backend-n`.
fn renamed_generation(n: u64) -> Generation {
    let mut doc = minimal();
    doc["spec"]["routes"][0]["id"] = Value::from(format!("route-{n}"));
    doc["spec"]["backends"][0]["id"] = Value::from(format!("backend-{n}"));
    doc["spec"]["routes"][0]["action"]["backend_refs"][0]["backend_id"] =
        Value::from(format!("backend-{n}"));
    Generation::new(Snapshot::prepare(compile_doc(&doc), n).unwrap())
}

fn generation(n: u64) -> Generation {
    Generation::new(Snapshot::prepare(compile(), n).unwrap())
}

#[test]
fn drain_starts_once_and_expires_at_its_deadline() {
    let drain = Drain::default();
    let now = Instant::now();
    assert!(!drain.expired(now));
    assert!(drain.start(now + Duration::from_secs(60)));
    assert!(
        !drain.start(now + Duration::from_secs(1)),
        "a deadline is set once"
    );
    assert!(!drain.expired(now + Duration::from_secs(59)));
    assert!(drain.expired(now + Duration::from_secs(60)));
}

#[test]
fn lifecycle_fails_chunks_only_after_the_drain_deadline() {
    let drain = Arc::new(Drain::default());
    let lifecycle = Lifecycle::pinned(Arc::clone(&drain));
    assert!(lifecycle.check_chunk().is_ok());
    drain.start(Instant::now() - Duration::from_millis(1));
    let error = lifecycle.check_chunk().unwrap_err();
    assert_eq!(
        gateway_runtime::classify(&error),
        (503, "generation_drained")
    );
}

#[test]
fn retired_generations_are_held_until_no_request_pins_them() {
    let tracker = GenerationTracker::new(generation(1));
    // A request pins generation 1 before the reload.
    let pinned = Arc::clone(&tracker_active(&tracker));
    tracker.activate(generation(2), Instant::now());
    let retained = tracker.retained();
    assert_eq!(retained.len(), 1);
    assert_eq!(
        (
            retained[0].generation,
            retained[0].pinned,
            retained[0].draining
        ),
        (1, 1, false)
    );
    assert!(tracker.sweep().is_empty(), "still pinned");
    drop(pinned);
    let drained = tracker.sweep();
    assert_eq!(
        drained
            .iter()
            .map(|g| g.snapshot.generation())
            .collect::<Vec<_>>(),
        [1]
    );
    assert!(tracker.retained().is_empty());
}

#[test]
fn more_than_the_retained_limit_starts_the_drain_of_the_oldest() {
    let tracker = GenerationTracker::new(generation(1));
    let mut pins = vec![tracker_active(&tracker)];
    let now = Instant::now();
    for n in 2..=(RETAINED_LIMIT as u64 + 2) {
        tracker.activate(generation(n), now);
        pins.push(tracker_active(&tracker));
    }
    let retained = tracker.retained();
    assert_eq!(retained.len(), RETAINED_LIMIT + 1);
    // Only the oldest (beyond the newest RETAINED_LIMIT) drains.
    let draining: Vec<u64> = retained
        .iter()
        .filter(|r| r.draining)
        .map(|r| r.generation)
        .collect();
    assert_eq!(draining, [1]);
    assert_eq!(pins[0].drain().deadline(), Some(now + DRAIN_GRACE));
}

#[test]
fn unpinned_retired_generations_do_not_start_the_drain_of_a_pinned_one() {
    let tracker = GenerationTracker::new(generation(1));
    // Only generation 1 is pinned (a long-lived WebSocket).
    let pin = tracker_active(&tracker);
    for n in 2..=(RETAINED_LIMIT as u64 + 2) {
        tracker.activate(generation(n), Instant::now());
    }
    let retained = tracker.retained();
    assert_eq!(retained.len(), RETAINED_LIMIT + 1, "none swept yet");
    assert!(
        retained.iter().all(|r| !r.draining),
        "only one retired generation is pinned: {retained:?}"
    );
    assert_eq!(pin.drain().deadline(), None);
}

#[test]
fn pinned_generations_beyond_the_limit_drain_oldest_first() {
    let tracker = GenerationTracker::new(generation(1));
    let mut pins = vec![tracker_active(&tracker)];
    for n in 2..=(RETAINED_LIMIT as u64 + 3) {
        tracker.activate(generation(n), Instant::now());
        pins.push(tracker_active(&tracker));
    }
    // Generations 1..=5 retired and pinned, 6 active: 1 and 2 are beyond the
    // newest three.
    let draining: Vec<u64> = tracker
        .retained()
        .iter()
        .filter(|r| r.draining)
        .map(|r| r.generation)
        .collect();
    assert_eq!(draining, [1, 2]);
}

/// Records `(generation, thread name)` of every drained generation. The first
/// `panics` calls panic after recording nothing.
struct Spy {
    drained: Mutex<Vec<(u64, String)>>,
    panics: Mutex<u32>,
    panicked: AtomicBool,
}

impl Spy {
    fn new(panics: u32) -> Arc<Self> {
        Arc::new(Self {
            drained: Mutex::new(Vec::new()),
            panics: Mutex::new(panics),
            panicked: AtomicBool::new(false),
        })
    }

    fn drained(&self) -> Vec<(u64, String)> {
        self.drained.lock().unwrap().clone()
    }
}

impl Telemetry for Spy {
    fn generation_drained(&self, generation: u64) {
        {
            let mut panics = self.panics.lock().unwrap();
            if *panics > 0 {
                *panics -= 1;
                self.panicked.store(true, Ordering::SeqCst);
                drop(panics);
                panic!("telemetry hook exploded");
            }
        }
        let name = std::thread::current().name().unwrap_or("").to_string();
        self.drained.lock().unwrap().push((generation, name));
    }
}

fn wait_until(what: &str, mut done: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while !done() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[test]
fn the_janitor_drops_a_retired_generation_only_after_its_last_pin() {
    let tracker = Arc::new(GenerationTracker::new(generation(1)));
    let spy = Spy::new(0);
    spawn_janitor(Arc::clone(&tracker), spy.clone()).unwrap();
    let pin = tracker_active(&tracker);
    tracker.activate(generation(2), Instant::now());
    // Two janitor ticks pass while the request still pins generation 1.
    std::thread::sleep(2 * gateway_runtime::JANITOR_TICK + Duration::from_millis(200));
    assert!(spy.drained().is_empty(), "swept while pinned");
    assert_eq!(tracker.retained().len(), 1);
    // The request finishes on a worker thread; the janitor does the drop.
    std::thread::Builder::new()
        .name("worker".into())
        .spawn(move || drop(pin))
        .unwrap()
        .join()
        .unwrap();
    wait_until("the janitor to drain generation 1", || {
        !spy.drained().is_empty()
    });
    assert_eq!(spy.drained(), [(1, "generations".to_string())]);
    assert!(tracker.retained().is_empty());
    assert_eq!(tracker.active_snapshot().generation(), 2);
}

#[test]
fn a_panicking_telemetry_hook_does_not_stop_the_janitor() {
    let tracker = Arc::new(GenerationTracker::new(generation(1)));
    let spy = Spy::new(1);
    spawn_janitor(Arc::clone(&tracker), spy.clone()).unwrap();
    tracker.activate(generation(2), Instant::now());
    wait_until("the hook to panic", || spy.panicked.load(Ordering::SeqCst));
    // The next retired generation must still be swept and reported.
    tracker.activate(generation(3), Instant::now());
    wait_until("generation 2 to drain", || !spy.drained().is_empty());
    assert_eq!(spy.drained(), [(2, "generations".to_string())]);
    assert!(tracker.retained().is_empty());
}

/// Records each `generations_dropped` call as sorted id lists.
#[derive(Default)]
struct PruneSpy {
    calls: Mutex<Vec<(Vec<String>, Vec<String>)>>,
}

impl Telemetry for PruneSpy {
    fn generations_dropped(&self, routes: &HashSet<String>, backends: &HashSet<String>) {
        let sorted = |ids: &HashSet<String>| ids.iter().cloned().collect::<BTreeSet<_>>();
        self.calls.lock().unwrap().push((
            sorted(routes).into_iter().collect(),
            sorted(backends).into_iter().collect(),
        ));
    }
}

#[test]
fn a_drop_reports_the_ids_of_every_generation_still_held() {
    let tracker = Arc::new(GenerationTracker::new(renamed_generation(1)));
    let spy = Arc::new(PruneSpy::default());
    spawn_janitor(Arc::clone(&tracker), spy.clone()).unwrap();
    let pin_1 = tracker_active(&tracker);
    tracker.activate(renamed_generation(2), Instant::now());
    let pin_2 = tracker_active(&tracker);
    tracker.activate(renamed_generation(3), Instant::now());
    // Nothing is dropped while both retired generations are pinned.
    std::thread::sleep(2 * gateway_runtime::JANITOR_TICK + Duration::from_millis(200));
    assert!(spy.calls.lock().unwrap().is_empty(), "pruned before a drop");

    drop(pin_1);
    wait_until("the janitor to drop generation 1", || {
        !spy.calls.lock().unwrap().is_empty()
    });
    // Generation 2 is still pinned, so its ids are kept with the active ones.
    assert_eq!(
        spy.calls.lock().unwrap().clone(),
        [(
            vec!["route-2".to_string(), "route-3".to_string()],
            vec!["backend-2".to_string(), "backend-3".to_string()]
        )]
    );
    drop(pin_2);
    wait_until("the janitor to drop generation 2", || {
        spy.calls.lock().unwrap().len() == 2
    });
    assert_eq!(
        spy.calls.lock().unwrap()[1],
        (vec!["route-3".to_string()], vec!["backend-3".to_string()])
    );
}

/// The active snapshot, as a request would pin it.
fn tracker_active(tracker: &GenerationTracker) -> Arc<Snapshot> {
    tracker.active_snapshot()
}
