//! One persistent connection per plugin server definition (spec §9.1): a
//! manager task owns connect, handshake, reconnect with backoff and the
//! background probe; the request path only reads the published channel.

use std::future::Future;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::{CompiledPluginServer, Problem};
use serde_json::json;
use tokio::sync::{Notify, oneshot, watch};
use tokio::task::JoinHandle;
use tonic::Status;
use tonic::transport::Channel;

use crate::events::{Level, emit};
use crate::plugin_step::PLUGIN_INVALID;
use crate::python_plugin::circuit::{Backoff, Change, Circuit, State, jitter_unit};
use crate::python_plugin::describe::{Bound, PROTOCOL_VERSION, check_bindings};
use crate::python_plugin::error::map_status;
use crate::python_plugin::gate::Gate;
use crate::python_plugin::plugin_proto::plugin_service_client::PluginServiceClient;
use crate::python_plugin::plugin_proto::{DescribeRequest, DescribeResponse};
use crate::python_plugin::runtime;
use crate::python_plugin::socket::{self, Fault};

/// How long one handshake may take once the socket is connected: the HTTP/2
/// setup plus `Describe` share this budget (spec §9.6: 1 s per server).
pub const HANDSHAKE_LIMIT: Duration = Duration::from_secs(1);
/// Slack on top of a gRPC deadline for the local timer: tonic enforces the
/// deadline itself, the timer only catches a server that never answers at all.
const LOCAL_TIMER_SLACK: Duration = Duration::from_millis(50);
/// The hard bound of one half-open probe; `Describe` carries a 1 s deadline
/// of its own, this covers everything around it.
const PROBE_LIMIT: Duration = Duration::from_millis(1100);
/// How often the connected manager looks at the circuit for a due probe.
const PROBE_TICK: Duration = Duration::from_millis(250);
/// A connection that stayed up this long resets the backoff.
const STABLE: Duration = Duration::from_secs(10);
/// `Describe` replies are small; this bounds a misbehaving server.
const MAX_DESCRIBE_BYTES: usize = 1 << 20;

/// Why the last connection attempt failed.
///
/// On Linux a server that listens but never accepts can show up as
/// `Unreachable` rather than `TimedOut` at connect time (a full backlog
/// refuses a unix connect instead of blocking it); both are retried the same
/// way, so the difference only shows in the reported reason.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Failure {
    Fault(Fault),
    /// The server answered `Describe` with another protocol, or not at all
    /// as a plugin server.
    Incompatible,
}

impl Failure {
    pub fn error(self) -> &'static str {
        match self {
            Failure::Fault(fault) => fault.error(),
            Failure::Incompatible => "incompatible",
        }
    }
}

/// Why `verify` refused.
#[derive(Debug)]
pub enum VerifyError {
    /// The socket is unreachable, unsafe or too slow: `PLUGIN_UNAVAILABLE`.
    Unavailable(Fault),
    /// The server answered but does not match the entries: `PLUGIN_INVALID`.
    Invalid(Vec<Problem>),
}

#[derive(Debug, Clone)]
enum Attempt {
    Pending,
    Up(Arc<DescribeResponse>),
    Failed(Failure),
}

fn state_name(attempt: &Attempt) -> &'static str {
    match attempt {
        Attempt::Up(_) => "connected",
        Attempt::Failed(Failure::Fault(Fault::Unsafe)) => "unsafe",
        Attempt::Failed(Failure::Incompatible) => "incompatible",
        Attempt::Pending | Attempt::Failed(_) => "connecting",
    }
}

/// What a failed `Describe` says about the server. A status that is not a
/// transport or timeout failure means the server is not a plugin server of
/// this protocol, except `RESOURCE_EXHAUSTED`: a busy server is up, it just
/// did not answer now, so it counts as slow rather than incompatible.
fn failure_of(status: &Status) -> Failure {
    match map_status(status).code {
        "plugin_unavailable" => Failure::Fault(Fault::Unreachable),
        "plugin_timeout" | "plugin_overloaded" => Failure::Fault(Fault::TimedOut),
        _ => Failure::Incompatible,
    }
}

/// What `/v1/status` and the scrape-time metrics read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServerStatus {
    pub id: String,
    pub state: &'static str,
    pub circuit: State,
    pub in_flight: usize,
    pub queue_depth: usize,
    pub last_error_code: Option<&'static str>,
    pub connected_at_ms: Option<u64>,
    pub up: bool,
    pub circuit_opens: u64,
    pub reconnects: u64,
}

pub(crate) struct Shared {
    pub(crate) def: CompiledPluginServer,
    pub(crate) gate: Gate,
    pub(crate) circuit: Mutex<Circuit>,
    /// The channel of the live connection, `None` while there is none.
    pub(crate) channel: watch::Sender<Option<Channel>>,
    attempt: watch::Sender<Attempt>,
    kick: Notify,
    opens: AtomicU64,
    reconnects: AtomicU64,
    connected_at_ms: AtomicU64,
    last_error: Mutex<Option<&'static str>>,
}

fn unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_millis() as u64)
}

/// The half-open slot of the circuit (spec §9.5, D12). `Circuit::probe_due`
/// hands the slot out once and it stays taken until `probe_result` reports, so
/// the holder reports on every way out: the outcome of `run`, or a failure
/// when the probe is cancelled or dropped without having run.
struct Probe<'a> {
    shared: &'a Shared,
    reported: bool,
}

impl Probe<'_> {
    fn report(&mut self, ok: bool) {
        if !self.reported {
            self.reported = true;
            self.shared.probe_result(ok);
        }
    }

    /// Runs `check` for at most `PROBE_LIMIT` and reports its outcome.
    async fn run(mut self, check: impl Future<Output = bool>) {
        let ok = tokio::time::timeout(PROBE_LIMIT, check)
            .await
            .unwrap_or(false);
        self.report(ok);
    }
}

impl Drop for Probe<'_> {
    fn drop(&mut self) {
        self.report(false);
    }
}

impl Shared {
    fn new(def: CompiledPluginServer) -> Arc<Self> {
        Arc::new(Shared {
            gate: Gate::new(def.max_in_flight, def.queue_capacity),
            circuit: Mutex::new(Circuit::new(
                def.circuit_failure_threshold,
                def.circuit_open_ms,
            )),
            channel: watch::channel(None).0,
            attempt: watch::channel(Attempt::Pending).0,
            kick: Notify::new(),
            opens: AtomicU64::new(0),
            reconnects: AtomicU64::new(0),
            connected_at_ms: AtomicU64::new(0),
            last_error: Mutex::new(None),
            def,
        })
    }

    fn lock_circuit(&self) -> std::sync::MutexGuard<'_, Circuit> {
        self.circuit.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn set_last_error(&self, error: Option<&'static str>) {
        *self.last_error.lock().unwrap_or_else(|e| e.into_inner()) = error;
    }

    /// One event line and the counter for a circuit state change.
    pub(crate) fn circuit_event(&self, change: Change) {
        match change {
            Change::Opened => {
                self.opens.fetch_add(1, Ordering::Relaxed);
                emit(
                    Level::Warn,
                    "plugin_circuit_open",
                    json!({ "server": self.def.id }),
                );
            }
            Change::Closed => emit(
                Level::Info,
                "plugin_circuit_closed",
                json!({ "server": self.def.id }),
            ),
        }
    }

    fn probe_result(&self, ok: bool) {
        let change = self.lock_circuit().probe_result(ok, Instant::now());
        if let Some(change) = change {
            self.circuit_event(change);
        }
    }

    /// The probe slot when the circuit asks for one (it moves to half-open
    /// here). Polled on a timer: the circuit only leaves `Open` when asked.
    fn probe_due(&self) -> Option<Probe<'_>> {
        let due = self.lock_circuit().probe_due(Instant::now());
        due.then_some(Probe {
            shared: self,
            reported: false,
        })
    }

    /// The probe of D12: one `Describe` on the live connection with a 1 s
    /// deadline; no connection is a failed probe.
    async fn probe_connection(&self, probe: Probe<'_>) {
        let channel = self.channel.borrow().clone();
        probe
            .run(async move {
                match channel {
                    Some(channel) => describe(&channel, HANDSHAKE_LIMIT)
                        .await
                        .is_ok_and(|info| info.protocol_version == PROTOCOL_VERSION),
                    None => false,
                }
            })
            .await;
    }

    fn publish(&self, channel: Channel, info: Arc<DescribeResponse>, first: bool) {
        if !first {
            self.reconnects.fetch_add(1, Ordering::Relaxed);
        }
        self.connected_at_ms.store(unix_ms(), Ordering::Relaxed);
        self.set_last_error(None);
        self.channel.send_replace(Some(channel));
        self.attempt.send_replace(Attempt::Up(info));
        emit(
            Level::Info,
            "plugin_server_connected",
            json!({ "server": self.def.id }),
        );
    }

    /// The connection ended (the server went away).
    fn lost(&self, reason: &'static str, retry_in: Duration) {
        self.channel.send_replace(None);
        self.connected_at_ms.store(0, Ordering::Relaxed);
        self.set_last_error(Some("unreachable"));
        self.attempt
            .send_replace(Attempt::Failed(Failure::Fault(Fault::Unreachable)));
        emit(
            Level::Warn,
            "plugin_server_disconnected",
            json!({ "server": self.def.id, "reason": reason, "retry_in_ms": retry_in.as_millis() as u64 }),
        );
    }

    /// A connect or handshake attempt failed; one event per change.
    fn failed(&self, failure: Failure, retry_in: Duration) {
        let same = matches!(&*self.attempt.borrow(), Attempt::Failed(f) if *f == failure);
        self.set_last_error(Some(failure.error()));
        self.attempt.send_replace(Attempt::Failed(failure));
        if same {
            return;
        }
        match failure {
            Failure::Incompatible => emit(
                Level::Error,
                "plugin_server_incompatible",
                json!({ "server": self.def.id, "code": PLUGIN_INVALID }),
            ),
            Failure::Fault(fault) => emit(
                Level::Warn,
                "plugin_server_disconnected",
                json!({ "server": self.def.id, "reason": fault.reason(), "retry_in_ms": retry_in.as_millis() as u64 }),
            ),
        }
    }

    /// The `Describe` answer of the current connection; after a failed
    /// attempt it reconnects at once instead of waiting out the backoff.
    async fn handshake(&self, limit: Duration) -> Result<Arc<DescribeResponse>, Failure> {
        let mut seen = self.attempt.subscribe();
        // One caller turns a failure back into a pending attempt and wakes the
        // manager; concurrent callers just wait for the same attempt.
        let retry = self.attempt.send_if_modified(|attempt| {
            let failed = matches!(attempt, Attempt::Failed(_));
            if failed {
                *attempt = Attempt::Pending;
            }
            failed
        });
        if retry {
            self.kick.notify_one();
        }
        let settled = tokio::time::timeout(
            limit,
            seen.wait_for(|attempt| !matches!(attempt, Attempt::Pending)),
        )
        .await;
        let Ok(Ok(attempt)) = settled else {
            return Err(Failure::Fault(Fault::TimedOut));
        };
        match &*attempt {
            Attempt::Up(info) => Ok(Arc::clone(info)),
            Attempt::Failed(failure) => Err(*failure),
            Attempt::Pending => Err(Failure::Fault(Fault::TimedOut)),
        }
    }
}

/// One `Describe` on `channel` within `limit`. Tonic enforces the deadline
/// (it reports `Cancelled` with a `TimeoutExpired` source); the outer timer is
/// for a server that accepts the connection and then never speaks.
async fn describe(channel: &Channel, limit: Duration) -> Result<DescribeResponse, Failure> {
    if limit.is_zero() {
        return Err(Failure::Fault(Fault::TimedOut));
    }
    let mut client =
        PluginServiceClient::new(channel.clone()).max_decoding_message_size(MAX_DESCRIBE_BYTES);
    let mut request = tonic::Request::new(DescribeRequest {});
    request.set_timeout(limit);
    match tokio::time::timeout(limit + LOCAL_TIMER_SLACK, client.describe(request)).await {
        Err(_) => Err(Failure::Fault(Fault::TimedOut)),
        Ok(Ok(reply)) => Ok(reply.into_inner()),
        Ok(Err(status)) => Err(failure_of(&status)),
    }
}

async fn connect_once(
    shared: &Shared,
) -> Result<(Channel, oneshot::Receiver<()>, Arc<DescribeResponse>), Failure> {
    let stream = socket::open(&shared.def).await.map_err(Failure::Fault)?;
    // The HTTP/2 setup does not wait for the server, so a server that accepts
    // and then stays silent only shows at `Describe`; both share one budget.
    let deadline = Instant::now() + HANDSHAKE_LIMIT;
    let left = || deadline.saturating_duration_since(Instant::now());
    let (channel, closed) = socket::channel(stream, left())
        .await
        .map_err(Failure::Fault)?;
    let info = describe(&channel, left()).await?;
    if info.protocol_version != PROTOCOL_VERSION {
        return Err(Failure::Incompatible);
    }
    Ok((channel, closed, Arc::new(info)))
}

/// The manager: connect, hold the connection (probing a half-open circuit),
/// reconnect with backoff. Aborted when the client is dropped.
async fn manage(shared: Arc<Shared>) {
    let mut backoff = Backoff::new();
    let mut first = true;
    loop {
        match connect_once(&shared).await {
            Ok((channel, mut closed, info)) => {
                let up_since = Instant::now();
                shared.publish(channel, info, first);
                first = false;
                loop {
                    tokio::select! {
                        _ = &mut closed => break,
                        () = tokio::time::sleep(PROBE_TICK) => {
                            if let Some(probe) = shared.probe_due() {
                                shared.probe_connection(probe).await;
                            }
                        }
                    }
                }
                if up_since.elapsed() >= STABLE {
                    backoff.reset();
                }
                let delay = backoff.next(jitter_unit());
                shared.lost("eof", delay);
                wait(&shared, delay).await;
            }
            Err(failure) => {
                let delay = backoff.next(jitter_unit());
                shared.failed(failure, delay);
                wait(&shared, delay).await;
            }
        }
    }
}

/// Sleeps `delay`, or less when `handshake` asks for an attempt now.
async fn wait(shared: &Shared, delay: Duration) {
    tokio::select! {
        () = tokio::time::sleep(delay) => {}
        () = shared.kick.notified() => {}
    }
}

/// The client of one plugin server definition.
pub struct PythonPluginClient {
    shared: Arc<Shared>,
    manager: JoinHandle<()>,
}

impl PythonPluginClient {
    /// Builds the client and starts connecting on the plugin runtime.
    pub fn start(def: CompiledPluginServer) -> Self {
        let shared = Shared::new(def);
        let manager = runtime().spawn(manage(Arc::clone(&shared)));
        Self { shared, manager }
    }

    #[allow(dead_code)] // used by the request path of the next task
    pub(crate) fn shared(&self) -> &Arc<Shared> {
        &self.shared
    }

    pub fn definition(&self) -> &CompiledPluginServer {
        &self.shared.def
    }

    /// The `Describe` answer of the current connection, or why there is none:
    /// after a failed attempt it reconnects at once instead of waiting out the
    /// backoff, and `Fault::TimedOut` means nothing was ready within `limit`.
    pub async fn handshake(&self, limit: Duration) -> Result<Arc<DescribeResponse>, Failure> {
        self.shared.handshake(limit).await
    }

    /// The D7 handshake checks for the entries bound to this server.
    pub async fn verify(&self, bound: &[Bound<'_>], limit: Duration) -> Result<(), VerifyError> {
        match self.handshake(limit).await {
            Ok(info) => {
                let problems = check_bindings(&info, bound);
                if problems.is_empty() {
                    Ok(())
                } else {
                    Err(VerifyError::Invalid(problems))
                }
            }
            Err(Failure::Fault(fault)) => Err(VerifyError::Unavailable(fault)),
            Err(Failure::Incompatible) => Err(VerifyError::Invalid(
                bound
                    .first()
                    .map(|b| {
                        Problem::new(
                            PLUGIN_INVALID,
                            format!("/spec/plugins/{}/plugin", b.spec_index),
                            format!("the plugin server does not speak {PROTOCOL_VERSION}"),
                        )
                    })
                    .into_iter()
                    .collect(),
            )),
        }
    }

    pub fn status(&self) -> ServerStatus {
        let shared = &self.shared;
        let attempt = shared.attempt.borrow().clone();
        let connected_at = shared.connected_at_ms.load(Ordering::Relaxed);
        ServerStatus {
            id: shared.def.id.clone(),
            state: state_name(&attempt),
            circuit: shared.lock_circuit().state(),
            in_flight: shared.gate.in_flight(),
            queue_depth: shared.gate.queue_depth(),
            last_error_code: *shared.last_error.lock().unwrap_or_else(|e| e.into_inner()),
            connected_at_ms: (connected_at != 0).then_some(connected_at),
            up: matches!(attempt, Attempt::Up(_)),
            circuit_opens: shared.opens.load(Ordering::Relaxed),
            reconnects: shared.reconnects.load(Ordering::Relaxed),
        }
    }
}

impl Drop for PythonPluginClient {
    fn drop(&mut self) {
        // The last generation that used this client is gone: stop the manager
        // and release the published channel. Calls still running hold the
        // shared state, and without this the connection would stay open for
        // as long as any of them does.
        self.manager.abort();
        self.shared.channel.send_replace(None);
    }
}

#[cfg(test)]
mod tests {
    use tonic::Code;
    use tonic::transport::Endpoint;

    use super::*;

    fn def(open_ms: u32) -> CompiledPluginServer {
        CompiledPluginServer {
            id: "s".into(),
            socket_path: "/nonexistent-dir/s.sock".into(),
            max_in_flight: 4,
            queue_capacity: 4,
            queue_timeout_ms: 5,
            max_request_bytes: 32768,
            max_response_bytes: 16384,
            connect_timeout_ms: 50,
            circuit_failure_threshold: 1,
            circuit_open_ms: open_ms,
            peer_uid: None,
        }
    }

    /// A shared state whose circuit is open and, at `open_ms` 0, due at once.
    fn opened() -> Arc<Shared> {
        let shared = Shared::new(def(0));
        let change = shared.lock_circuit().record_failure(Instant::now());
        shared.circuit_event(change.unwrap());
        shared
    }

    fn lazy_channel() -> Channel {
        Endpoint::from_static("http://plugin.invalid").connect_lazy()
    }

    #[test]
    fn the_state_name_follows_the_last_attempt() {
        let up = Attempt::Up(Arc::new(DescribeResponse::default()));
        assert_eq!(state_name(&up), "connected");
        assert_eq!(state_name(&Attempt::Pending), "connecting");
        assert_eq!(
            state_name(&Attempt::Failed(Failure::Fault(Fault::Unsafe))),
            "unsafe"
        );
        assert_eq!(
            state_name(&Attempt::Failed(Failure::Incompatible)),
            "incompatible"
        );
        assert_eq!(
            state_name(&Attempt::Failed(Failure::Fault(Fault::Unreachable))),
            "connecting"
        );
        assert_eq!(
            state_name(&Attempt::Failed(Failure::Fault(Fault::TimedOut))),
            "connecting"
        );
    }

    #[test]
    fn failures_have_a_last_error_code() {
        assert_eq!(Failure::Fault(Fault::Unsafe).error(), "socket_unsafe");
        assert_eq!(Failure::Fault(Fault::Unreachable).error(), "unreachable");
        assert_eq!(Failure::Fault(Fault::TimedOut).error(), "timeout");
        assert_eq!(Failure::Incompatible.error(), "incompatible");
    }

    #[test]
    fn a_failed_describe_is_classified_by_what_it_says_about_the_server() {
        let timeout = {
            let mut status = Status::new(Code::Cancelled, "Timeout expired");
            status.set_source(Arc::new(tonic::TimeoutExpired(())));
            status
        };
        let cases = [
            (timeout, Failure::Fault(Fault::TimedOut)),
            (
                Status::new(Code::DeadlineExceeded, ""),
                Failure::Fault(Fault::TimedOut),
            ),
            (
                Status::new(Code::Unavailable, ""),
                Failure::Fault(Fault::Unreachable),
            ),
            (
                Status::new(Code::ResourceExhausted, ""),
                Failure::Fault(Fault::TimedOut),
            ),
            (Status::new(Code::Unimplemented, ""), Failure::Incompatible),
            (Status::new(Code::Internal, ""), Failure::Incompatible),
            (Status::new(Code::OutOfRange, ""), Failure::Incompatible),
        ];
        for (status, expected) in cases {
            assert_eq!(failure_of(&status), expected, "{status:?}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_probe_that_succeeds_closes_the_circuit() {
        let shared = opened();
        let probe = shared.probe_due().expect("a probe is due");
        assert_eq!(shared.lock_circuit().state(), State::HalfOpen);
        probe.run(async { true }).await;
        assert_eq!(shared.lock_circuit().state(), State::Closed);
        assert!(shared.probe_due().is_none());
    }

    #[tokio::test(start_paused = true)]
    async fn a_probe_that_fails_reopens_it() {
        let shared = opened();
        shared.probe_due().unwrap().run(async { false }).await;
        assert_eq!(shared.lock_circuit().state(), State::Open);
        assert_eq!(shared.opens.load(Ordering::Relaxed), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn a_probe_that_never_answers_fails_at_its_limit() {
        let shared = opened();
        let started = tokio::time::Instant::now();
        shared
            .probe_due()
            .unwrap()
            .run(std::future::pending())
            .await;
        assert_eq!(shared.lock_circuit().state(), State::Open);
        assert_eq!(started.elapsed(), PROBE_LIMIT);
    }

    #[tokio::test(start_paused = true)]
    async fn a_probe_without_a_connection_fails() {
        let shared = opened();
        let probe = shared.probe_due().unwrap();
        shared.probe_connection(probe).await;
        assert_eq!(shared.lock_circuit().state(), State::Open);
    }

    #[tokio::test(start_paused = true)]
    async fn a_probe_dropped_before_it_runs_or_cancelled_while_running_reports_failure() {
        // Dropped without ever running.
        let shared = opened();
        drop(shared.probe_due().unwrap());
        assert_eq!(shared.lock_circuit().state(), State::Open);
        // The slot is free again: the next period hands out a new probe.
        assert!(shared.probe_due().is_some());

        // Cancelled in the middle of the check: the probe future is polled
        // once, then the other branch wins and drops it.
        let shared = opened();
        let probe = shared.probe_due().unwrap();
        tokio::select! {
            () = probe.run(std::future::pending()) => unreachable!("the check never answers"),
            () = tokio::task::yield_now() => {}
        }
        assert_eq!(shared.lock_circuit().state(), State::Open);
        assert!(shared.probe_due().is_some(), "no half-open slot is leaked");
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_attempt_is_retried_at_once_by_the_next_handshake() {
        let shared = Shared::new(def(1000));
        shared
            .attempt
            .send_replace(Attempt::Failed(Failure::Fault(Fault::Unreachable)));
        let asker = tokio::spawn({
            let shared = Arc::clone(&shared);
            async move { shared.handshake(Duration::from_secs(1)).await }
        });
        // The manager is woken, and the attempt is pending again.
        tokio::time::timeout(Duration::from_secs(1), shared.kick.notified())
            .await
            .expect("the manager is asked to retry");
        assert_eq!(state_name(&shared.attempt.borrow()), "connecting");
        let info = Arc::new(DescribeResponse::default());
        shared.attempt.send_replace(Attempt::Up(Arc::clone(&info)));
        let got = asker.await.unwrap().expect("the handshake succeeds");
        assert!(Arc::ptr_eq(&got, &info));
    }

    #[tokio::test(start_paused = true)]
    async fn a_handshake_that_finds_no_answer_in_time_times_out() {
        let shared = Shared::new(def(1000));
        let started = tokio::time::Instant::now();
        let result = shared.handshake(Duration::from_millis(300)).await;
        assert_eq!(result.unwrap_err(), Failure::Fault(Fault::TimedOut));
        assert_eq!(started.elapsed(), Duration::from_millis(300));
    }

    #[tokio::test(start_paused = true)]
    async fn a_handshake_reports_the_failure_that_settled_the_attempt() {
        let shared = Shared::new(def(1000));
        let asker = tokio::spawn({
            let shared = Arc::clone(&shared);
            async move { shared.handshake(Duration::from_secs(1)).await }
        });
        tokio::task::yield_now().await;
        shared
            .attempt
            .send_replace(Attempt::Failed(Failure::Incompatible));
        assert_eq!(asker.await.unwrap().unwrap_err(), Failure::Incompatible);
    }

    #[tokio::test]
    async fn dropping_the_client_releases_the_published_channel() {
        let client = PythonPluginClient::start(def(1000));
        let shared = Arc::clone(client.shared());
        shared.channel.send_replace(Some(lazy_channel()));
        assert!(shared.channel.borrow().is_some());
        drop(client);
        assert!(shared.channel.borrow().is_none());
    }
}
