use std::sync::Arc;
use std::time::{Duration, Instant};

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{
    DRAIN_GRACE, Drain, Generation, GenerationTracker, Lifecycle, RETAINED_LIMIT, Snapshot,
};
use serde_json::Value;

fn compile() -> CompiledConfig {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    let doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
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

/// The active snapshot, as a request would pin it.
fn tracker_active(tracker: &GenerationTracker) -> Arc<Snapshot> {
    tracker.active_snapshot()
}
