//! Which mode a reloader checks a configuration in: a reloader for a file is
//! standalone, one built for control-plane snapshots is managed. A listener
//! that names its certificate by secret reference is refused by the first and
//! passed on by the second.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::time::Duration;

use gateway_config::{CompileContext, Problem, compile_config, parse_config};
use gateway_runtime::{
    CAPABILITY_UNAVAILABLE, Generation, GenerationTracker, HealthProbes, JwksRefreshers, Loaded,
    NoTelemetry, ReloadOutcome, Reloader, ReloaderParts, Snapshot, SnapshotStore, Trigger,
    prepare_generation,
};
use serde_json::{Value, json};

fn minimal() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

/// The minimal document with its listener served over HTTPS and naming its
/// certificate and key by reference.
fn by_reference() -> Value {
    let mut doc = minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    doc
}

fn load(doc: &Value) -> Result<Loaded, Vec<Problem>> {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    let config = compile_config(native, &CompileContext::standalone()).map_err(|e| e.problems)?;
    Ok(Loaded {
        config,
        sha256: "next".into(),
    })
}

fn parts(loader: Box<gateway_runtime::Loader>) -> (ReloaderParts, Arc<SnapshotStore>) {
    let first = Generation::new(Snapshot::prepare(load(&minimal()).unwrap().config, 1).unwrap());
    let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
    let tracker = Arc::new(GenerationTracker::new(first));
    let parts = ReloaderParts {
        path: PathBuf::from("/nonexistent/gateway.json"),
        loader,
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
    };
    (parts, store)
}

fn refused_as_unavailable(outcome: &ReloadOutcome) -> bool {
    matches!(outcome, ReloadOutcome::Invalid(problems)
        if problems.iter().any(|p| p.code == CAPABILITY_UNAVAILABLE))
}

#[test]
fn a_reloader_for_a_file_refuses_secret_references() {
    let (parts, store) = parts(Box::new(|_: &Path| load(&by_reference())));
    let reloader = Reloader::new(parts);
    let outcome = reloader.reload(Trigger::Admin, false);
    let ReloadOutcome::Invalid(problems) = outcome else {
        panic!("expected a refusal, got {outcome:?}");
    };
    assert_eq!(problems.len(), 1);
    assert_eq!(problems[0].code, CAPABILITY_UNAVAILABLE);
    assert_eq!(problems[0].pointer, "/spec/listeners/0/tls/certificate_ref");
    assert_eq!(store.load().generation(), 1);
}

#[test]
fn a_reloader_for_snapshots_does_not_refuse_secret_references() {
    let (parts, store) = parts(Box::new(|_: &Path| {
        unreachable!("a managed reloader never reads a file")
    }));
    let reloader = Reloader::new_managed(
        parts,
        Box::new(|bytes: &[u8]| load(&serde_json::from_slice(bytes).unwrap())),
    );
    let outcome = reloader.apply_bytes(
        Trigger::Managed,
        &serde_json::to_vec(&by_reference()).unwrap(),
    );
    // Whatever stops it later (the listener changes protocol, a bundle that
    // is not there), it is not the capability check of a standalone process.
    assert!(!refused_as_unavailable(&outcome), "{outcome:?}");
    assert_eq!(store.load().generation(), 1);
}

#[test]
fn both_kinds_of_reloader_accept_a_document_without_references() {
    let (parts, _) = parts(Box::new(|_: &Path| load(&minimal())));
    assert!(!refused_as_unavailable(
        &Reloader::new(parts).reload(Trigger::Admin, false)
    ));
    let (parts, _) = parts_unused();
    let reloader = Reloader::new_managed(
        parts,
        Box::new(|bytes: &[u8]| load(&serde_json::from_slice(bytes).unwrap())),
    );
    let outcome = reloader.apply_bytes(Trigger::Managed, &serde_json::to_vec(&minimal()).unwrap());
    assert!(!refused_as_unavailable(&outcome), "{outcome:?}");
}

fn parts_unused() -> (ReloaderParts, Arc<SnapshotStore>) {
    parts(Box::new(|_: &Path| {
        unreachable!("a managed reloader never reads a file")
    }))
}
