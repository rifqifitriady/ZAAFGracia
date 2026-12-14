//! The probe scheduler (spec §3). One process-wide `upstream-health` thread
//! runs a current-thread tokio runtime, never a Pingora worker. Each
//! endpoint with `active` health has one task, which holds its state by
//! `Weak` plus the state's cancel receiver: when the last generation holding
//! the state is dropped, the task ends at once, aborting a probe in flight
//! (dropping the probe future closes its connection). At most
//! `MAX_PROBES_IN_FLIGHT` probes run at once; `timeout_ms` starts once a
//! permit is held, and a task that waits a whole interval for one skips that
//! round without changing health.

use std::future::Future;
use std::net::SocketAddr;
use std::pin::Pin;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Weak};
use std::task::Poll;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use async_trait::async_trait;
use serde_json::json;
use tokio::sync::{Semaphore, mpsc, oneshot};

use super::state::{EndpointState, Jitter, SplitMix};
use super::{Cause, report};
use crate::events::{Level, Telemetry, emit};
use crate::generation::guarded;
use crate::tls::CaBundle;

/// Name of the probe thread.
pub const HEALTH_THREAD: &str = "upstream-health";
/// Probes in flight at once, process-wide.
pub const MAX_PROBES_IN_FLIGHT: usize = 64;

/// What one endpoint's probe task needs, copied out of its generation.
#[derive(Clone)]
pub struct ProbeTarget {
    pub backend: String,
    /// Resolved at prepare, as for requests: no DNS on the probe path.
    pub address: SocketAddr,
    /// SNI and verified name; `Some` exactly on a TLS backend.
    pub server_name: Option<String>,
    /// The backend's `ca_file` bundle; `None` means the system trust store.
    pub ca: Option<CaBundle>,
    /// `HTTP2` backend: h2 over TLS, prior-knowledge h2c in plaintext.
    pub http2: bool,
    /// `Some`: HTTP `GET path`; `None`: TCP (and TLS) connect probe.
    pub path: Option<String>,
    /// `Host` of the HTTP probe (spec §4.4).
    pub host: String,
    /// Inclusive `expected_status` range.
    pub status: (u16, u16),
    pub interval: Duration,
    pub timeout: Duration,
}

/// Runs one probe. The scheduler bounds it by `target.timeout` and drops it
/// when it overruns or the endpoint goes away.
#[async_trait]
pub trait Prober: Send + Sync + 'static {
    async fn probe(&self, target: &ProbeTarget) -> Result<(), Cause>;
}

type Registration = (Weak<EndpointState>, ProbeTarget);

/// The process-wide probe scheduler. Dropping it closes the channel, which
/// ends the thread and every task, and joins the thread.
pub struct HealthProbes {
    sender: Option<mpsc::UnboundedSender<Registration>>,
    running: Arc<AtomicUsize>,
    thread: Option<JoinHandle<()>>,
}

impl HealthProbes {
    /// Starts the `upstream-health` thread with the Pingora prober.
    pub fn start(telemetry: Arc<dyn Telemetry>) -> std::io::Result<Arc<Self>> {
        Self::start_with(Arc::new(super::probe::PingoraProber::new()), telemetry)
    }

    /// Starts the thread with `prober`. Fails if the thread or its runtime
    /// cannot be built (`serve` exits 3 `HEALTH_UNAVAILABLE`).
    pub fn start_with(
        prober: Arc<dyn Prober>,
        telemetry: Arc<dyn Telemetry>,
    ) -> std::io::Result<Arc<Self>> {
        // Unbounded so `add` never blocks: a reload thread or a SIGHUP reload
        // inside `block_on` may call it. Volume is one entry per endpoint.
        let (sender, mut receiver) = mpsc::unbounded_channel::<Registration>();
        let (ready_tx, ready_rx) = std::sync::mpsc::sync_channel::<Result<(), String>>(1);
        let running: Arc<AtomicUsize> = Arc::default();
        let counter = Arc::clone(&running);
        let thread = std::thread::Builder::new()
            .name(HEALTH_THREAD.into())
            .spawn(move || {
                let runtime = match tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                {
                    Ok(runtime) => runtime,
                    Err(error) => {
                        let _ = ready_tx.send(Err(error.to_string()));
                        return;
                    }
                };
                let _ = ready_tx.send(Ok(()));
                runtime.block_on(async move {
                    let permits = Arc::new(Semaphore::new(MAX_PROBES_IN_FLIGHT));
                    while let Some((endpoint, target)) = receiver.recv().await {
                        // Claiming the cancel receiver gives a state carried
                        // into several generations exactly one task.
                        let Some(cancel) = endpoint
                            .upgrade()
                            .and_then(|state| state.take_probe_cancel())
                        else {
                            continue;
                        };
                        tokio::spawn(probe_loop(
                            endpoint,
                            target,
                            cancel,
                            Arc::clone(&prober),
                            Arc::clone(&permits),
                            Arc::clone(&telemetry),
                            Running::new(&counter),
                        ));
                    }
                });
            })?;
        match ready_rx.recv() {
            Ok(Ok(())) => {}
            Ok(Err(error)) => {
                let _ = thread.join();
                return Err(std::io::Error::other(format!(
                    "build upstream health runtime: {error}"
                )));
            }
            Err(_) => {
                let _ = thread.join();
                return Err(std::io::Error::other(
                    "upstream health thread ended at startup",
                ));
            }
        }
        Ok(Arc::new(Self {
            sender: Some(sender),
            running,
            thread: Some(thread),
        }))
    }

    /// Starts probing every endpoint whose state has no task yet. Never
    /// blocks. Called only once a generation is published (spec §6).
    pub fn add(&self, endpoints: Vec<(Weak<EndpointState>, ProbeTarget)>) {
        let Some(sender) = &self.sender else { return };
        for registration in endpoints {
            if let Err(rejected) = sender.send(registration) {
                emit(
                    Level::Error,
                    "upstream_health_unavailable",
                    json!({ "backend": rejected.0.1.backend }),
                );
            }
        }
    }

    /// Number of running probe tasks.
    pub fn live(&self) -> usize {
        self.running.load(Ordering::SeqCst)
    }
}

impl Drop for HealthProbes {
    fn drop(&mut self) {
        self.sender = None;
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

/// Counts a running task until it ends (return, panic or abort).
struct Running(Arc<AtomicUsize>);

impl Running {
    fn new(counter: &Arc<AtomicUsize>) -> Self {
        counter.fetch_add(1, Ordering::SeqCst);
        Self(Arc::clone(counter))
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Runs `work` unless `cancel` resolves first (its sender lives in the
/// endpoint state and is dropped with it). `None` when cancelled; `work` is
/// dropped either way before this returns.
async fn until_cancelled<F: Future>(
    cancel: &mut oneshot::Receiver<()>,
    work: F,
) -> Option<F::Output> {
    let mut work = std::pin::pin!(work);
    std::future::poll_fn(|cx| {
        if let Poll::Ready(output) = work.as_mut().poll(cx) {
            return Poll::Ready(Some(output));
        }
        match Pin::new(&mut *cancel).poll(cx) {
            Poll::Ready(_) => Poll::Ready(None),
            Poll::Pending => Poll::Pending,
        }
    })
    .await
}

/// One endpoint's probe task (spec §3): first probe at `U[0, interval)`,
/// then `interval × U[0.9, 1.1]` after each probe finished.
async fn probe_loop(
    endpoint: Weak<EndpointState>,
    target: ProbeTarget,
    mut cancel: oneshot::Receiver<()>,
    prober: Arc<dyn Prober>,
    permits: Arc<Semaphore>,
    telemetry: Arc<dyn Telemetry>,
    _running: Running,
) {
    let mut jitter = SplitMix::new();
    let first = target.interval.mul_f64(jitter.unit());
    if until_cancelled(&mut cancel, tokio::time::sleep(first))
        .await
        .is_none()
    {
        return;
    }
    loop {
        let acquire = tokio::time::timeout(target.interval, Arc::clone(&permits).acquire_owned());
        let permit = match until_cancelled(&mut cancel, acquire).await {
            None | Some(Ok(Err(_))) => return,
            Some(Ok(Ok(permit))) => permit,
            Some(Err(_)) => {
                // No permit within one interval: skip the round. The wait
                // was the round's interval, so ask again at once.
                guarded("upstream_probe", || {
                    telemetry.upstream_probe(&target.backend, "skipped", None)
                });
                continue;
            }
        };
        let started = Instant::now();
        let probe = tokio::time::timeout(target.timeout, prober.probe(&target));
        let Some(outcome) = until_cancelled(&mut cancel, probe).await else {
            return;
        };
        drop(permit);
        let (result, duration) = match outcome {
            Ok(result) => (result, started.elapsed()),
            // A timed-out probe is observed at its timeout (spec §7).
            Err(_) => (Err(Cause::Timeout), target.timeout),
        };
        let label = if result.is_ok() { "success" } else { "failure" };
        guarded("upstream_probe", || {
            telemetry.upstream_probe(&target.backend, label, Some(duration))
        });
        let Some(state) = endpoint.upgrade() else {
            return;
        };
        if let Some(transition) = state.record_probe(result, Instant::now()) {
            report(&*telemetry, &state, &transition);
        }
        // Never keep the state alive across a sleep.
        drop(state);
        let pause = target.interval.mul_f64(0.9 + 0.2 * jitter.unit());
        if until_cancelled(&mut cancel, tokio::time::sleep(pause))
            .await
            .is_none()
        {
            return;
        }
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::sync::Mutex;
    use std::sync::atomic::AtomicBool;

    use super::*;
    use crate::events::NoTelemetry;
    use crate::health::Admission;
    use crate::health::testing::{active, health};

    fn target(backend: &str, interval_ms: u64, timeout_ms: u64) -> ProbeTarget {
        ProbeTarget {
            backend: backend.into(),
            address: "127.0.0.1:9".parse().unwrap(),
            server_name: None,
            ca: None,
            http2: false,
            path: Some("/healthz".into()),
            host: "127.0.0.1:9".into(),
            status: (200, 399),
            interval: Duration::from_millis(interval_ms),
            timeout: Duration::from_millis(timeout_ms),
        }
    }

    fn endpoint(backend: &str, unhealthy: u32) -> Arc<EndpointState> {
        Arc::new(EndpointState::new(
            backend,
            "127.0.0.1:9",
            health(Some(active(unhealthy, 1)), None, 100),
            Box::new(SplitMix::new()),
        ))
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

    /// Runs its closure when dropped (a probe future being cancelled).
    struct OnDrop<F: FnMut()>(F);

    impl<F: FnMut()> Drop for OnDrop<F> {
        fn drop(&mut self) {
            (self.0)()
        }
    }

    /// Counts probe results per (backend, result).
    #[derive(Default)]
    struct Recorder(Mutex<HashMap<(String, &'static str), usize>>);

    impl Recorder {
        fn count(&self, backend: &str, result: &str) -> usize {
            self.0
                .lock()
                .unwrap()
                .iter()
                .filter(|((b, r), _)| b == backend && *r == result)
                .map(|(_, n)| *n)
                .sum()
        }

        fn total(&self, result: &str) -> usize {
            self.0
                .lock()
                .unwrap()
                .iter()
                .filter(|((_, r), _)| *r == result)
                .map(|(_, n)| *n)
                .sum()
        }
    }

    impl Telemetry for Recorder {
        fn upstream_probe(&self, backend: &str, result: &'static str, _duration: Option<Duration>) {
            *self
                .0
                .lock()
                .unwrap()
                .entry((backend.to_string(), result))
                .or_default() += 1;
        }
    }

    /// Never answers. Counts the probes running now, the most at once, and
    /// the probes started per backend.
    #[derive(Default)]
    struct Hanging {
        now: AtomicUsize,
        most: AtomicUsize,
        started: Mutex<HashMap<String, usize>>,
    }

    #[async_trait]
    impl Prober for Hanging {
        async fn probe(&self, target: &ProbeTarget) -> Result<(), Cause> {
            *self
                .started
                .lock()
                .unwrap()
                .entry(target.backend.clone())
                .or_default() += 1;
            let running = self.now.fetch_add(1, Ordering::SeqCst) + 1;
            self.most.fetch_max(running, Ordering::SeqCst);
            let _leave = OnDrop(|| {
                self.now.fetch_sub(1, Ordering::SeqCst);
            });
            std::future::pending::<()>().await;
            Ok(())
        }
    }

    /// Answers at once with whatever the test set.
    struct Answer(Mutex<Result<(), Cause>>);

    #[async_trait]
    impl Prober for Answer {
        async fn probe(&self, _target: &ProbeTarget) -> Result<(), Cause> {
            *self.0.lock().unwrap()
        }
    }

    /// Hangs until cancelled and says so.
    #[derive(Default)]
    struct HangUntilDropped {
        started: AtomicBool,
        aborted: AtomicBool,
    }

    #[async_trait]
    impl Prober for HangUntilDropped {
        async fn probe(&self, _target: &ProbeTarget) -> Result<(), Cause> {
            self.started.store(true, Ordering::SeqCst);
            let _aborted = OnDrop(|| self.aborted.store(true, Ordering::SeqCst));
            std::future::pending::<()>().await;
            Ok(())
        }
    }

    #[test]
    fn at_most_64_probes_run_at_once_and_starved_rounds_are_skipped_not_failed() {
        let prober = Arc::new(Hanging::default());
        let recorder = Arc::new(Recorder::default());
        let probes = HealthProbes::start_with(prober.clone(), recorder.clone()).unwrap();
        // 200 hanging endpoints with interval = timeout: demand is about
        // 100 probe slots, so rounds are starved.
        let endpoints: Vec<_> = (0..200).map(|i| endpoint(&format!("b{i}"), 10)).collect();
        probes.add(
            endpoints
                .iter()
                .map(|e| (Arc::downgrade(e), target(e.backend(), 300, 300)))
                .collect(),
        );
        assert!(wait_until(|| recorder.total("skipped") > 0
            && recorder.total("failure") >= 2 * MAX_PROBES_IN_FLIGHT));
        // Stop the scheduler first, so the counts below no longer move.
        drop(probes);
        assert_eq!(prober.most.load(Ordering::SeqCst), MAX_PROBES_IN_FLIGHT);
        assert_eq!(recorder.total("success"), 0);
        let started = prober.started.lock().unwrap().clone();
        for e in &endpoints {
            let ran = started.get(e.backend()).copied().unwrap_or(0);
            let failed = recorder.count(e.backend(), "failure");
            // Every failure is a probe that ran and timed out; a starved
            // round is `skipped` and never a failure. At most one probe per
            // endpoint was cut short by the shutdown.
            assert!(
                failed <= ran && ran - failed <= 1,
                "{}: ran {ran}, failed {failed}",
                e.backend()
            );
        }
    }

    #[test]
    fn one_task_per_endpoint_state_ending_within_a_second_of_its_drop() {
        let probes =
            HealthProbes::start_with(Arc::new(Answer(Mutex::new(Ok(())))), Arc::new(NoTelemetry))
                .unwrap();
        let e = endpoint("api", 1);
        let t = target("api", 100, 50);
        probes.add(vec![
            (Arc::downgrade(&e), t.clone()),
            (Arc::downgrade(&e), t.clone()),
        ]);
        probes.add(vec![(Arc::downgrade(&e), t)]);
        assert!(wait_until(|| probes.live() == 1));
        std::thread::sleep(Duration::from_millis(300));
        assert_eq!(
            probes.live(),
            1,
            "a state carried by several generations has one task"
        );
        let dropped = Instant::now();
        drop(e);
        assert!(wait_until(|| probes.live() == 0));
        assert!(dropped.elapsed() < Duration::from_secs(1));
    }

    #[test]
    fn dropping_the_endpoint_state_aborts_its_probe_in_flight() {
        let prober = Arc::new(HangUntilDropped::default());
        let probes = HealthProbes::start_with(prober.clone(), Arc::new(NoTelemetry)).unwrap();
        let e = endpoint("api", 1);
        probes.add(vec![(Arc::downgrade(&e), target("api", 100, 60_000))]);
        assert!(wait_until(|| prober.started.load(Ordering::SeqCst)));
        let dropped = Instant::now();
        drop(e);
        assert!(wait_until(|| prober.aborted.load(Ordering::SeqCst)));
        assert!(dropped.elapsed() < Duration::from_secs(1));
        assert!(wait_until(|| probes.live() == 0));
    }

    #[test]
    fn probe_results_drive_the_endpoint_state() {
        let answer = Arc::new(Answer(Mutex::new(Err(Cause::Status))));
        let probes = HealthProbes::start_with(answer.clone(), Arc::new(NoTelemetry)).unwrap();
        let e = endpoint("api", 1);
        probes.add(vec![(Arc::downgrade(&e), target("api", 100, 50))]);
        assert!(wait_until(
            || e.admission(Instant::now()) == Admission::Excluded
        ));
        *answer.0.lock().unwrap() = Ok(());
        assert!(wait_until(
            || e.admission(Instant::now()) == Admission::Usable
        ));
        drop(probes);
    }

    #[test]
    fn the_thread_stops_when_the_registry_is_dropped() {
        let probes =
            HealthProbes::start_with(Arc::new(Answer(Mutex::new(Ok(())))), Arc::new(NoTelemetry))
                .unwrap();
        let e = endpoint("api", 1);
        probes.add(vec![(Arc::downgrade(&e), target("api", 100, 50))]);
        assert!(wait_until(|| probes.live() == 1));
        let started = Instant::now();
        drop(probes);
        assert!(started.elapsed() < Duration::from_secs(3));
    }
}
