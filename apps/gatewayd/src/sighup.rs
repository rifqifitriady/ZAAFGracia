//! SIGHUP reloads the configuration; in managed mode it re-reads the identity
//! and reconnects instead (C2 spec §3.2). Pingora 0.9.1 installs no SIGHUP
//! handler, so without this the default action would end the process.
//! Signals that arrive while a reload runs are coalesced by tokio into one
//! more `recv`, so they cause at most one re-run.

use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::{Arc, OnceLock};

use gateway_runtime::{Level, Reloader, Trigger, emit};
use serde_json::json;
use tokio::signal::unix::{SignalKind, signal};

/// What SIGHUP does in managed mode.
pub type ManagedAction = Box<dyn Fn() + Send + Sync>;

#[derive(Default)]
pub struct SighupSlot {
    reloader: OnceLock<Arc<Reloader>>,
    managed: OnceLock<ManagedAction>,
}

impl SighupSlot {
    /// From now on SIGHUP reloads through `reloader`.
    pub fn attach(&self, reloader: Arc<Reloader>) {
        let _ = self.reloader.set(reloader);
    }

    /// Managed mode: from now on SIGHUP runs `action` and never reloads.
    pub fn attach_managed(&self, action: ManagedAction) {
        let _ = self.managed.set(action);
    }
}

/// Registers the SIGHUP handler on thread `sighup` and returns once it is
/// registered. Call before anything slow at startup.
pub fn install() -> std::io::Result<Arc<SighupSlot>> {
    let slot = Arc::new(SighupSlot::default());
    let thread_slot = Arc::clone(&slot);
    let (registered_tx, registered_rx) = std::sync::mpsc::sync_channel(1);
    std::thread::Builder::new()
        .name("sighup".into())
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
                let mut hangups = match signal(SignalKind::hangup()) {
                    Ok(hangups) => hangups,
                    Err(error) => {
                        let _ = registered_tx.send(Err(error));
                        return;
                    }
                };
                let _ = registered_tx.send(Ok(()));
                while hangups.recv().await.is_some() {
                    if let Some(action) = thread_slot.managed.get() {
                        if catch_unwind(AssertUnwindSafe(action)).is_err() {
                            emit(
                                Level::Error,
                                "sighup_panicked",
                                json!({ "trigger": "sighup" }),
                            );
                        }
                        continue;
                    }
                    match thread_slot.reloader.get() {
                        // Blocking is fine: this runtime runs nothing else.
                        // `reload` contains its own panics; this guard keeps the
                        // thread alive (tokio's handler stays installed, so a dead
                        // thread would swallow every later SIGHUP).
                        Some(reloader) => {
                            if catch_unwind(AssertUnwindSafe(|| {
                                reloader.reload(Trigger::Signal, true)
                            }))
                            .is_err()
                            {
                                emit(
                                    Level::Error,
                                    "reload_panicked",
                                    json!({ "trigger": "sighup" }),
                                );
                            }
                        }
                        None => emit(
                            Level::Warn,
                            "reload_ignored",
                            json!({ "trigger": "sighup", "reason": "starting" }),
                        ),
                    }
                }
            });
        })?;
    registered_rx
        .recv()
        .map_err(|_| std::io::Error::other("the SIGHUP thread ended early"))??;
    Ok(slot)
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::time::{Duration, Instant};

    use gateway_runtime::{
        Generation, GenerationTracker, HealthProbes, JwksRefreshers, NoTelemetry, PREPARE_TIMEOUT,
        ReloaderParts, Snapshot, SnapshotStore, prepare_generation,
    };

    use super::*;

    fn wait_until(seconds: u64, condition: impl Fn() -> bool) -> bool {
        let deadline = Instant::now() + Duration::from_secs(seconds);
        while Instant::now() < deadline {
            if condition() {
                return true;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        false
    }

    fn hangup() {
        let status = std::process::Command::new("kill")
            .args(["-HUP", &std::process::id().to_string()])
            .status()
            .unwrap();
        assert!(status.success());
    }

    /// A reloader whose loader is slow, counts its calls and rejects the
    /// file, so no generation is ever published.
    fn slow_rejecting_reloader(
        calls: Arc<AtomicUsize>,
        in_loader: Arc<AtomicBool>,
    ) -> Arc<Reloader> {
        let example = format!(
            "{}/../../examples/standalone/gateway-minimal.json",
            env!("CARGO_MANIFEST_DIR")
        );
        let config = crate::config_file::load(std::path::Path::new(&example))
            .ok()
            .unwrap();
        let first = Generation::new(Snapshot::prepare(config, 1).ok().unwrap());
        let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
        let tracker = Arc::new(GenerationTracker::new(first));
        Arc::new(Reloader::new(ReloaderParts {
            path: example.into(),
            loader: Box::new(move |_| {
                calls.fetch_add(1, Ordering::SeqCst);
                in_loader.store(true, Ordering::SeqCst);
                std::thread::sleep(Duration::from_millis(400));
                in_loader.store(false, Ordering::SeqCst);
                Err(Vec::<gateway_config::Problem>::new())
            }),
            prepare: Box::new(prepare_generation),
            prepare_timeout: PREPARE_TIMEOUT,
            store,
            tracker,
            telemetry: Arc::new(NoTelemetry),
            ready: Arc::new(AtomicBool::new(true)),
            shutting_down: Arc::new(AtomicBool::new(false)),
            initial_sha256: String::new(),
            jwks: JwksRefreshers::start().unwrap(),
            health: HealthProbes::start(Arc::new(NoTelemetry)).unwrap(),
        }))
    }

    /// Many SIGHUPs during one reload collapse into exactly one more run.
    #[test]
    fn hangups_during_a_reload_coalesce_into_one_rerun() {
        let calls = Arc::new(AtomicUsize::new(0));
        let in_loader = Arc::new(AtomicBool::new(false));
        let slot = install().unwrap();
        slot.attach(slow_rejecting_reloader(
            Arc::clone(&calls),
            Arc::clone(&in_loader),
        ));

        hangup();
        assert!(
            wait_until(30, || in_loader.load(Ordering::SeqCst)),
            "the first reload never started"
        );
        for _ in 0..5 {
            hangup();
        }
        // Two runs: the first one and the single coalesced re-run.
        assert!(wait_until(30, || calls.load(Ordering::SeqCst) >= 2));
        // Give any wrongly separate run time to show up, then check.
        std::thread::sleep(Duration::from_millis(1500));
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert!(!in_loader.load(Ordering::SeqCst));
    }
}
