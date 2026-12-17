//! One persistent connection per plugin server definition (spec §9.1): a
//! manager task owns connect, handshake, reconnect with backoff and the
//! background probe; the request path only reads the published channel.

use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::{CompiledPluginServer, CompiledPythonPlugin, Problem};
use serde_json::{Value, json};
use tokio::sync::{Notify, oneshot, watch};
use tokio::task::{JoinError, JoinHandle};
use tonic::Status;
use tonic::transport::Channel;

use crate::events::{Level, emit};
use crate::plugin_step::PLUGIN_INVALID;
use crate::python_plugin::circuit::{Backoff, Change, Circuit, State, jitter_unit};
use crate::python_plugin::describe::{Bound, PROTOCOL_VERSION, check_bindings};
use crate::python_plugin::error::{CallError, map_status};
use crate::python_plugin::gate::{Gate, Permit};
use crate::python_plugin::output::{Decision, decide};
use crate::python_plugin::plugin_proto::plugin_service_client::PluginServiceClient;
use crate::python_plugin::plugin_proto::{
    DescribeRequest, DescribeResponse, ExecuteRequest, ExecuteResponse,
};
use crate::python_plugin::runtime;
use crate::python_plugin::socket::{self, Closed, Fault};
use gateway_telemetry::PluginError;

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

/// What a status snapshot reads together with the attempt. Every change of
/// the attempt is made while this lock is held, and `status` reads under it,
/// so a snapshot never mixes two states.
#[derive(Debug, Clone, Default)]
struct Link {
    connected_at_ms: Option<u64>,
    last_error: Option<&'static str>,
    /// The failure whose event line was written since the server was last
    /// connected: the same failure again is not a new state, so no new line.
    reported: Option<Failure>,
}

/// A connected channel, the end-of-connection signal and the `Describe`
/// answer.
type Connected = (Channel, oneshot::Receiver<Closed>, Arc<DescribeResponse>);

pub(crate) struct Shared {
    pub(crate) def: CompiledPluginServer,
    pub(crate) gate: Gate,
    pub(crate) circuit: Mutex<Circuit>,
    /// The channel of the live connection, `None` while there is none.
    pub(crate) channel: watch::Sender<Option<Channel>>,
    attempt: watch::Sender<Attempt>,
    link: Mutex<Link>,
    kick: Notify,
    opens: AtomicU64,
    reconnects: AtomicU64,
    /// `plugin_client_fault` was written for this client: one line per
    /// client, never one per request (spec 11.4).
    fault_logged: AtomicBool,
    /// The event lines this server wrote, for the tests.
    #[cfg(test)]
    written: Mutex<Vec<Value>>,
}

fn unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_millis() as u64)
}

/// The half-open slot of the circuit (spec §9.5, D12). `Circuit::probe_due`
/// hands the slot out once and it stays taken until `probe_result` reports, so
/// the holder reports on every way out: the outcome of `run`, or a failure
/// when the probe is cancelled or dropped without having run. A slot that was
/// never handed out is never built, so it can never report.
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
            link: Mutex::new(Link::default()),
            kick: Notify::new(),
            opens: AtomicU64::new(0),
            reconnects: AtomicU64::new(0),
            fault_logged: AtomicBool::new(false),
            #[cfg(test)]
            written: Mutex::new(Vec::new()),
            def,
        })
    }

    fn lock_circuit(&self) -> std::sync::MutexGuard<'_, Circuit> {
        self.circuit.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn lock_link(&self) -> std::sync::MutexGuard<'_, Link> {
        self.link.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Writes one event line.
    fn event(&self, level: Level, name: &str, fields: Value) {
        #[cfg(test)]
        {
            let mut line = fields.clone();
            line["level"] = level.as_str().into();
            line["event"] = name.into();
            self.written
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(line);
        }
        emit(level, name, fields);
    }

    /// One event line and the counter for a circuit state change.
    pub(crate) fn circuit_event(&self, change: Change) {
        match change {
            Change::Opened => {
                self.opens.fetch_add(1, Ordering::Relaxed);
                self.event(
                    Level::Warn,
                    "plugin_circuit_open",
                    json!({ "server": self.def.id }),
                );
            }
            Change::Closed => self.event(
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
        // Lazy on purpose: building the slot when nothing is due would drop
        // it at once, and its drop reports a failed probe.
        due.then(|| Probe {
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
        {
            let mut link = self.lock_link();
            *link = Link {
                connected_at_ms: Some(unix_ms()),
                last_error: None,
                reported: None,
            };
            self.channel.send_replace(Some(channel));
            self.attempt.send_replace(Attempt::Up(info));
        }
        self.event(
            Level::Info,
            "plugin_server_connected",
            json!({ "server": self.def.id }),
        );
    }

    /// The connection ended: `reason` is `eof` or `reset`, as the stream saw
    /// it. The failure it leaves is already reported by this line.
    fn lost(&self, reason: &'static str, retry_in: Duration) {
        let failure = Failure::Fault(Fault::Unreachable);
        {
            let mut link = self.lock_link();
            *link = Link {
                connected_at_ms: None,
                last_error: Some(failure.error()),
                reported: Some(failure),
            };
            self.channel.send_replace(None);
            self.attempt.send_replace(Attempt::Failed(failure));
        }
        self.event(
            Level::Warn,
            "plugin_server_disconnected",
            json!({ "server": self.def.id, "reason": reason, "retry_in_ms": retry_in.as_millis() as u64 }),
        );
    }

    /// A connect or handshake attempt failed. Only a failure that differs from
    /// the one already reported since the server was last connected writes an
    /// event line, so a server that stays down is not logged on every retry
    /// (or on every handshake that asks for one).
    ///
    /// The spec has no event for a server that never connected: its closed
    /// set of `plugin_server_disconnected` reasons includes `socket_unsafe`
    /// and `timeout`, which only a connect attempt can produce, so a failed
    /// first connect is reported with the same event.
    fn failed(&self, failure: Failure, retry_in: Duration) {
        let fresh = {
            let mut link = self.lock_link();
            link.last_error = Some(failure.error());
            let fresh = link.reported != Some(failure);
            link.reported = Some(failure);
            self.attempt.send_replace(Attempt::Failed(failure));
            fresh
        };
        if !fresh {
            return;
        }
        match failure {
            Failure::Incompatible => self.event(
                Level::Error,
                "plugin_server_incompatible",
                json!({ "server": self.def.id, "code": PLUGIN_INVALID }),
            ),
            Failure::Fault(fault) => self.event(
                Level::Warn,
                "plugin_server_disconnected",
                json!({ "server": self.def.id, "reason": fault.reason(), "retry_in_ms": retry_in.as_millis() as u64 }),
            ),
        }
    }

    /// Turns a failed attempt back into a pending one; true for the one caller
    /// that did, which must wake the manager. Concurrent callers find the
    /// attempt already pending and just wait for it.
    fn begin_retry(&self) -> bool {
        let _link = self.lock_link();
        self.attempt.send_if_modified(|attempt| {
            let failed = matches!(attempt, Attempt::Failed(_));
            if failed {
                *attempt = Attempt::Pending;
            }
            failed
        })
    }

    /// The `Describe` answer of the current connection; after a failed
    /// attempt it reconnects at once instead of waiting out the backoff.
    ///
    /// Not for the request path: each call after a failure makes the manager
    /// try again immediately.
    async fn handshake(&self, limit: Duration) -> Result<Arc<DescribeResponse>, Failure> {
        let mut seen = self.attempt.subscribe();
        if self.begin_retry() {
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

    fn status(&self) -> ServerStatus {
        let (attempt, link) = {
            let link = self.lock_link();
            (self.attempt.borrow().clone(), link.clone())
        };
        ServerStatus {
            id: self.def.id.clone(),
            state: state_name(&attempt),
            circuit: self.lock_circuit().state(),
            in_flight: self.gate.in_flight(),
            queue_depth: self.gate.queue_depth(),
            last_error_code: link.last_error,
            connected_at_ms: link.connected_at_ms,
            up: matches!(attempt, Attempt::Up(_)),
            circuit_opens: self.opens.load(Ordering::Relaxed),
            reconnects: self.reconnects.load(Ordering::Relaxed),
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

async fn connect_once(shared: &Shared) -> Result<Connected, Failure> {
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

/// The manager: connect (with `connect`), hold the connection (probing a
/// half-open circuit), reconnect with backoff. Aborted when the client is
/// dropped.
async fn manage<C, F>(shared: Arc<Shared>, mut connect: C)
where
    C: FnMut() -> F,
    F: Future<Output = Result<Connected, Failure>>,
{
    let mut backoff = Backoff::new();
    let mut first = true;
    loop {
        match connect().await {
            Ok((channel, mut closed, info)) => {
                let up_since = tokio::time::Instant::now();
                shared.publish(channel, info, first);
                first = false;
                let ended = loop {
                    tokio::select! {
                        ended = &mut closed => break ended.unwrap_or(Closed::Eof),
                        () = tokio::time::sleep(PROBE_TICK) => {
                            if let Some(probe) = shared.probe_due() {
                                shared.probe_connection(probe).await;
                            }
                        }
                    }
                };
                if up_since.elapsed() >= STABLE {
                    backoff.reset();
                }
                let delay = backoff.next(jitter_unit());
                shared.lost(ended.reason(), delay);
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
        let connect = {
            let shared = Arc::clone(&shared);
            move || {
                let shared = Arc::clone(&shared);
                async move { connect_once(&shared).await }
            }
        };
        let manager = runtime().spawn(manage(Arc::clone(&shared), connect));
        Self { shared, manager }
    }

    pub(crate) fn shared(&self) -> &Arc<Shared> {
        &self.shared
    }

    pub fn definition(&self) -> &CompiledPluginServer {
        &self.shared.def
    }

    /// The `Describe` answer of the current connection, or why there is none:
    /// after a failed attempt it reconnects at once instead of waiting out the
    /// backoff, and `Fault::TimedOut` means nothing was ready within `limit`.
    /// For `prepare` and `check`, not for the request path.
    pub async fn handshake(&self, limit: Duration) -> Result<Arc<DescribeResponse>, Failure> {
        self.shared.handshake(limit).await
    }

    /// The D7 handshake checks for the entries bound to this server.
    pub async fn verify(&self, bound: &[Bound<'_>], limit: Duration) -> Result<(), VerifyError> {
        verdict(self.handshake(limit).await, bound)
    }

    pub fn status(&self) -> ServerStatus {
        self.shared.status()
    }
}

/// The D7 verdict on a handshake. With nothing bound there is nothing to
/// check against the answer, so a server that speaks another protocol passes
/// (as in `check_bindings`); an unreachable one is still unavailable.
fn verdict(
    handshake: Result<Arc<DescribeResponse>, Failure>,
    bound: &[Bound<'_>],
) -> Result<(), VerifyError> {
    match handshake {
        Ok(info) => {
            let problems = check_bindings(&info, bound);
            if problems.is_empty() {
                Ok(())
            } else {
                Err(VerifyError::Invalid(problems))
            }
        }
        Err(Failure::Fault(fault)) => Err(VerifyError::Unavailable(fault)),
        Err(Failure::Incompatible) => match bound.first() {
            Some(b) => Err(VerifyError::Invalid(vec![Problem::new(
                PLUGIN_INVALID,
                format!("/spec/plugins/{}/plugin", b.spec_index),
                format!("the plugin server does not speak {PROTOCOL_VERSION}"),
            )])),
            None => Ok(()),
        },
    }
}

/// The RPC carries the budget plus this; the local timer fires first and is
/// the authority (it drops the call, which cancels it on the server).
const HEADER_MARGIN: Duration = Duration::from_millis(5);

/// A spawned task that is aborted when this future is dropped: the request
/// future ending (client gone, deadline) cancels the RPC.
struct AbortOnDrop<T>(JoinHandle<T>);

impl<T> Future for AbortOnDrop<T> {
    type Output = Result<T, JoinError>;

    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        Pin::new(&mut self.0).poll(cx)
    }
}

impl<T> Drop for AbortOnDrop<T> {
    fn drop(&mut self) {
        self.0.abort();
    }
}

/// The least route time worth an RPC. A call whose route has less left than
/// this fails at once as an uncounted timeout instead of sending a request
/// that cannot be answered (and `remaining_timeout_ms`, which is the budget
/// less 1 ms, stays above zero).
const MIN_BUDGET: Duration = Duration::from_millis(2);

fn route_spent(route_left: Option<Duration>) -> bool {
    route_left.is_some_and(|left| left < MIN_BUDGET)
}

/// The RPC with its timeout header: the budget plus `HEADER_MARGIN`.
fn rpc_request(request: ExecuteRequest, budget: Duration) -> tonic::Request<ExecuteRequest> {
    let mut request = tonic::Request::new(request);
    request.set_timeout(budget + HEADER_MARGIN);
    request
}

/// The RPC itself, on the plugin runtime. The permit lives as long as the
/// task, so an aborted call frees its slot.
async fn execute(
    channel: Channel,
    request: ExecuteRequest,
    budget: Duration,
    max_response_bytes: usize,
    permit: Permit,
) -> Result<ExecuteResponse, CallError> {
    let _permit = permit;
    let mut client =
        PluginServiceClient::new(channel).max_decoding_message_size(max_response_bytes);
    let request = rpc_request(request, budget);
    match tokio::time::timeout(budget, client.execute(request)).await {
        Err(_) => Err(CallError::TIMEOUT),
        Ok(Err(status)) => Err(map_status(&status)),
        Ok(Ok(reply)) => Ok(reply.into_inner()),
    }
}

impl Shared {
    /// A slot and the RPC budget for one call, or why there is none. Nothing
    /// here reports to the circuit.
    ///
    /// The wait for a slot is at most `queue_timeout_ms` and at most what the
    /// route has left. A wait that ends because the route ran out is an
    /// uncounted timeout; one that ends at `queue_timeout_ms` (or finds the
    /// queue full) is `OVERLOADED`. The budget is `deadline` capped by the
    /// route time left after the wait. The circuit is looked at again once
    /// the slot is held: a call that queued before the circuit opened must
    /// not send anything now.
    async fn admit(
        &self,
        deadline: Duration,
        route_left: Option<Duration>,
    ) -> Result<(Permit, Duration), CallError> {
        let began = tokio::time::Instant::now();
        let queue_timeout = Duration::from_millis(u64::from(self.def.queue_timeout_ms));
        let wait = route_left.map_or(queue_timeout, |left| queue_timeout.min(left));
        let Ok(permit) = self.gate.acquire(wait).await else {
            let route_ended =
                route_left.is_some_and(|left| left <= queue_timeout) && began.elapsed() >= wait;
            return Err(if route_ended {
                CallError::ROUTE_TIMEOUT
            } else {
                CallError::OVERLOADED
            });
        };
        if !self.lock_circuit().allows() {
            return Err(CallError::UNAVAILABLE);
        }
        let mut budget = deadline;
        if let Some(left) = route_left {
            let left = left.saturating_sub(began.elapsed());
            if route_spent(Some(left)) {
                return Err(CallError::ROUTE_TIMEOUT);
            }
            budget = budget.min(left);
        }
        Ok((permit, budget))
    }

    /// Awaits the spawned call and validates its answer; dropping this future
    /// aborts the call. The decided outcome of a call that ran is reported to
    /// the circuit: a valid answer resets the consecutive count, a counted
    /// failure counts, and everything else (an overloaded server, a refused
    /// request, invalid output) neither counts nor resets it. A task that
    /// panicked or was cancelled says nothing about the server, so it reports
    /// nothing and leaves the count as it is.
    async fn finish(
        &self,
        task: JoinHandle<Result<ExecuteResponse, CallError>>,
        binding: &CompiledPythonPlugin,
    ) -> Result<Decision, CallError> {
        match AbortOnDrop(task).await {
            Ok(result) => {
                let decided = result.and_then(|response| decide(response, binding));
                self.settle(&decided);
                decided
            }
            Err(_) => {
                // A fault repeats for every call; the line is written once.
                if !self.fault_logged.swap(true, Ordering::AcqRel) {
                    self.event(
                        Level::Error,
                        "plugin_client_fault",
                        json!({ "server": self.def.id }),
                    );
                }
                Err(CallError::failed(PluginError::GrpcOther, false))
            }
        }
    }

    /// Feeds the circuit with the decided outcome of a call.
    fn settle(&self, result: &Result<Decision, CallError>) {
        let change = {
            let mut circuit = self.lock_circuit();
            match result {
                Ok(_) => {
                    circuit.record_success();
                    None
                }
                Err(e) if e.counted => circuit.record_failure(Instant::now()),
                Err(_) => None,
            }
        };
        if let Some(change) = change {
            self.circuit_event(change);
        }
    }
}

/// What `PythonPluginClient::call` came to.
#[derive(Debug)]
pub struct Answer {
    /// The validated answer, or why there is none. The error is not to be fed
    /// back to the circuit: the call already reported what concerns it.
    pub result: Result<Decision, CallError>,
    /// From reaching the gate (queue wait included) to the validated answer,
    /// when an RPC was attempted. `None` for a refusal made without one: an
    /// open circuit, a spent route, no connection, a full or timed out queue.
    pub took: Option<Duration>,
}

impl Answer {
    fn refused(error: CallError) -> Self {
        Answer {
            result: Err(error),
            took: None,
        }
    }
}

impl PythonPluginClient {
    /// One `Execute` (spec 9.2 to 9.5). The checks run in this order: an open
    /// circuit fails at once `UNAVAILABLE`; a route with no time left fails
    /// at once `plugin_timeout`, uncounted; no connection fails
    /// `UNAVAILABLE`; the gate admits (waiting no longer than the route has
    /// left) or fails `OVERLOADED`; the budget is the binding's deadline
    /// capped by the route time left. Dropping the returned future cancels
    /// the RPC on the server and frees the slot. The answer is validated here
    /// (`output::decide`, all or nothing) before the circuit hears of it.
    ///
    /// Only a call that reached the server (or found no connection) reports
    /// to the circuit; every refusal made here is left out, and the error it
    /// returns is not to be fed back. The request path never handshakes or
    /// asks for a probe: the manager owns both.
    pub async fn call(
        &self,
        binding: &CompiledPythonPlugin,
        mut request: ExecuteRequest,
        route_left: Option<Duration>,
    ) -> Answer {
        let shared = self.shared();
        if !shared.lock_circuit().allows() {
            return Answer::refused(CallError::UNAVAILABLE);
        }
        if route_spent(route_left) {
            return Answer::refused(CallError::ROUTE_TIMEOUT);
        }
        let Some(channel) = shared.channel.borrow().clone() else {
            let failed = Err(CallError::UNAVAILABLE);
            shared.settle(&failed);
            return Answer {
                result: failed,
                took: None,
            };
        };
        let deadline = Duration::from_millis(u64::from(binding.deadline_ms));
        let began = Instant::now();
        let (permit, budget) = match shared.admit(deadline, route_left).await {
            Ok(admitted) => admitted,
            Err(error) => return Answer::refused(error),
        };
        request.remaining_timeout_ms = (budget.as_millis() as u32).saturating_sub(1);
        let task = runtime().spawn(execute(
            channel,
            request,
            budget,
            shared.def.max_response_bytes as usize,
            permit,
        ));
        let result = shared.finish(task, binding).await;
        Answer {
            result,
            took: Some(began.elapsed()),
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
        if self.shared.channel.send_replace(None).is_some() {
            self.shared.event(
                Level::Info,
                "plugin_server_disconnected",
                json!({ "server": self.shared.def.id, "reason": "shutdown", "retry_in_ms": 0 }),
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use std::collections::VecDeque;
    use std::sync::atomic::AtomicUsize;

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

    // ---- events ------------------------------------------------------

    /// The names of the event lines this server wrote, in order.
    fn names(shared: &Shared) -> Vec<String> {
        shared
            .written
            .lock()
            .unwrap()
            .iter()
            .map(|line| line["event"].as_str().unwrap().to_owned())
            .collect()
    }

    fn lines(shared: &Shared) -> Vec<Value> {
        shared.written.lock().unwrap().clone()
    }

    #[tokio::test(start_paused = true)]
    async fn the_circuit_writes_one_line_for_each_change() {
        let shared = opened();
        assert_eq!(names(&shared), ["plugin_circuit_open"]);
        // The re-open after a failed probe is silent (spec §9.5).
        shared.probe_due().unwrap().run(async { false }).await;
        assert_eq!(names(&shared), ["plugin_circuit_open"]);
        shared.probe_due().unwrap().run(async { true }).await;
        assert_eq!(
            names(&shared),
            ["plugin_circuit_open", "plugin_circuit_closed"]
        );
        assert_eq!(shared.status().circuit_opens, 1);
        assert_eq!(lines(&shared)[0]["server"], "s");
        assert_eq!(lines(&shared)[0]["level"], "warn");
        assert_eq!(lines(&shared)[1]["level"], "info");
    }

    // ---- the probe slot ----------------------------------------------

    #[tokio::test(start_paused = true)]
    async fn a_second_poll_while_a_probe_runs_neither_fails_it_nor_reopens_the_circuit() {
        let shared = opened();
        let probe = shared.probe_due().expect("a probe is due");
        assert_eq!(shared.lock_circuit().state(), State::HalfOpen);
        // The timer ticks again while the probe is in flight: nothing is due
        // and nothing may be reported.
        for _ in 0..3 {
            assert!(shared.probe_due().is_none());
            assert_eq!(shared.lock_circuit().state(), State::HalfOpen);
        }
        probe.run(async { true }).await;
        assert_eq!(shared.lock_circuit().state(), State::Closed);
        assert_eq!(
            names(&shared),
            ["plugin_circuit_open", "plugin_circuit_closed"]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn a_tick_with_nothing_due_leaves_the_circuit_alone() {
        let shared = Shared::new(def(1000));
        for _ in 0..3 {
            assert!(shared.probe_due().is_none());
        }
        assert_eq!(shared.lock_circuit().state(), State::Closed);
        // Open but not yet due.
        shared.lock_circuit().record_failure(Instant::now());
        assert!(shared.probe_due().is_none());
        assert_eq!(shared.lock_circuit().state(), State::Open);
        assert!(names(&shared).is_empty());
    }

    #[test]
    fn the_probe_limit_outlasts_the_describe_deadline_and_its_timer() {
        assert_eq!(PROBE_LIMIT, Duration::from_millis(1100));
        assert!(PROBE_LIMIT > HANDSHAKE_LIMIT + LOCAL_TIMER_SLACK);
    }

    // ---- the handshake -----------------------------------------------

    #[test]
    fn only_one_of_many_concurrent_callers_turns_a_failure_into_a_retry() {
        for _ in 0..200 {
            let shared = Shared::new(def(1000));
            shared
                .attempt
                .send_replace(Attempt::Failed(Failure::Fault(Fault::Unreachable)));
            let barrier = Arc::new(std::sync::Barrier::new(8));
            let winners: usize = (0..8)
                .map(|_| {
                    let shared = Arc::clone(&shared);
                    let barrier = Arc::clone(&barrier);
                    std::thread::spawn(move || {
                        barrier.wait();
                        usize::from(shared.begin_retry())
                    })
                })
                .collect::<Vec<_>>()
                .into_iter()
                .map(|t| t.join().unwrap())
                .sum();
            assert_eq!(winners, 1);
        }
        // Nothing to retry while pending or up.
        let shared = Shared::new(def(1000));
        assert!(!shared.begin_retry());
        shared
            .attempt
            .send_replace(Attempt::Up(Arc::new(DescribeResponse::default())));
        assert!(!shared.begin_retry());
    }

    #[test]
    fn the_verdict_on_a_handshake() {
        let binding = gateway_config::CompiledPythonPlugin {
            id: "b".into(),
            server: "s".into(),
            server_index: 0,
            plugin: "enrich".into(),
            config_json: b"{}".to_vec(),
            input_headers: vec![],
            owned_headers: vec![],
            deadline_ms: 100,
            failure_mode: gateway_config::FailureMode::Closed,
            allow_reject: false,
        };
        let bound = [Bound {
            spec_index: 4,
            binding: &binding,
        }];
        match verdict(Err(Failure::Incompatible), &bound) {
            Err(VerifyError::Invalid(problems)) => {
                assert_eq!(problems.len(), 1);
                assert_eq!(
                    (problems[0].code, problems[0].pointer.as_str()),
                    ("PLUGIN_INVALID", "/spec/plugins/4/plugin")
                );
            }
            other => panic!("{other:?}"),
        }
        // Nothing bound: nothing to refuse, never an error without a problem.
        assert!(verdict(Err(Failure::Incompatible), &[]).is_ok());
        assert!(matches!(
            verdict(Err(Failure::Fault(Fault::Unsafe)), &[]),
            Err(VerifyError::Unavailable(Fault::Unsafe))
        ));
    }

    // ---- status ------------------------------------------------------

    #[test]
    fn a_status_snapshot_never_mixes_two_states() {
        let shared = Shared::new(def(1000));
        let writer = {
            let shared = Arc::clone(&shared);
            std::thread::spawn(move || {
                let info = Arc::new(DescribeResponse::default());
                for _ in 0..1000 {
                    shared.publish(lazy_channel_blocking(), Arc::clone(&info), true);
                    shared.lost("eof", Duration::ZERO);
                }
            })
        };
        while !writer.is_finished() {
            let s = shared.status();
            // Up goes with a connect time and no error; down goes with an
            // error and no connect time (before the first connect there is
            // neither).
            assert_eq!(s.up, s.connected_at_ms.is_some(), "{s:?}");
            assert_eq!(s.up, s.state == "connected", "{s:?}");
            if s.up {
                assert_eq!(s.last_error_code, None, "{s:?}");
            }
        }
        writer.join().unwrap();
    }

    /// A lazy channel needs a runtime context to be built.
    fn lazy_channel_blocking() -> Channel {
        let _guard = runtime().enter();
        lazy_channel()
    }

    // ---- the manager -------------------------------------------------

    enum Step {
        Fail(Failure),
        Up(oneshot::Receiver<Closed>),
    }

    /// Scripted connect attempts: each call takes the next step, and when the
    /// steps run out the attempt never finishes. Records when it was called.
    struct Script {
        steps: Mutex<VecDeque<Step>>,
        calls: Mutex<Vec<tokio::time::Instant>>,
        count: AtomicUsize,
    }

    impl Script {
        fn new(steps: Vec<Step>) -> Arc<Self> {
            Arc::new(Script {
                steps: Mutex::new(steps.into()),
                calls: Mutex::new(Vec::new()),
                count: AtomicUsize::new(0),
            })
        }

        fn calls(&self) -> Vec<tokio::time::Instant> {
            self.calls.lock().unwrap().clone()
        }
    }

    fn manager(shared: &Arc<Shared>, script: &Arc<Script>) -> tokio::task::JoinHandle<()> {
        let script = Arc::clone(script);
        tokio::spawn(manage(Arc::clone(shared), move || {
            let script = Arc::clone(&script);
            async move {
                script
                    .calls
                    .lock()
                    .unwrap()
                    .push(tokio::time::Instant::now());
                script.count.fetch_add(1, Ordering::Relaxed);
                let step = script.steps.lock().unwrap().pop_front();
                match step {
                    Some(Step::Fail(failure)) => Err(failure),
                    Some(Step::Up(closed)) => Ok((
                        lazy_channel(),
                        closed,
                        Arc::new(DescribeResponse::default()),
                    )),
                    None => std::future::pending().await,
                }
            }
        }))
    }

    fn within(gap: Duration, low_ms: u64, high_ms: u64) -> bool {
        gap >= Duration::from_millis(low_ms) && gap <= Duration::from_millis(high_ms)
    }

    fn gaps(calls: &[tokio::time::Instant]) -> Vec<Duration> {
        calls.windows(2).map(|w| w[1] - w[0]).collect()
    }

    const DOWN: Failure = Failure::Fault(Fault::Unreachable);

    #[tokio::test(start_paused = true)]
    async fn the_backoff_doubles_from_100_ms_to_5_s_with_jitter() {
        let shared = Shared::new(def(1000));
        let script = Script::new((0..9).map(|_| Step::Fail(DOWN)).collect());
        let task = manager(&shared, &script);
        tokio::time::sleep(Duration::from_secs(120)).await;
        task.abort();
        let calls = script.calls();
        assert_eq!(
            calls.len(),
            10,
            "nine failures, then the attempt that hangs"
        );
        // The delay after attempt k is half to all of the k-th step.
        let steps = [100, 200, 400, 800, 1600, 3200, 5000, 5000, 5000];
        for (k, (gap, step)) in gaps(&calls).into_iter().zip(steps).enumerate() {
            assert!(
                within(gap, step / 2, step),
                "gap {k} was {gap:?}, step {step}"
            );
        }
    }

    /// Up for `up_for`, then lost: the delay before the next attempt, after
    /// three earlier failures (which leave the next step at 800 ms).
    async fn delay_after_a_connection_that_lasted(up_for: Duration) -> Duration {
        let (closer, closed) = oneshot::channel();
        let shared = Shared::new(def(1000));
        let script = Script::new(vec![
            Step::Fail(DOWN),
            Step::Fail(DOWN),
            Step::Fail(DOWN),
            Step::Up(closed),
            Step::Fail(DOWN),
        ]);
        let task = manager(&shared, &script);
        tokio::time::sleep(Duration::from_secs(1)).await;
        let up_at = script.calls()[3];
        assert!(shared.status().up);
        tokio::time::sleep_until(up_at + up_for).await;
        let lost_at = tokio::time::Instant::now();
        closer.send(Closed::Eof).unwrap();
        tokio::time::sleep(Duration::from_secs(30)).await;
        task.abort();
        script.calls()[4] - lost_at
    }

    #[tokio::test(start_paused = true)]
    async fn a_connection_that_stayed_up_resets_the_backoff() {
        let gap = delay_after_a_connection_that_lasted(STABLE).await;
        assert!(within(gap, 50, 100), "{gap:?}");
    }

    #[tokio::test(start_paused = true)]
    async fn a_connection_that_did_not_last_keeps_the_backoff_growing() {
        for up_for in [Duration::from_secs(1), STABLE - Duration::from_millis(1)] {
            let gap = delay_after_a_connection_that_lasted(up_for).await;
            assert!(within(gap, 400, 800), "{up_for:?}: {gap:?}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn the_manager_writes_one_line_per_state_change() {
        let (first_closer, first) = oneshot::channel();
        let (second_closer, second) = oneshot::channel();
        let shared = Shared::new(def(1000));
        let script = Script::new(vec![
            Step::Fail(DOWN),
            Step::Fail(DOWN),
            Step::Fail(Failure::Fault(Fault::Unsafe)),
            Step::Fail(Failure::Incompatible),
            Step::Fail(Failure::Incompatible),
            Step::Up(first),
            // After the connection is lost, staying down is not news.
            Step::Fail(DOWN),
            Step::Fail(DOWN),
            Step::Up(second),
        ]);
        let task = manager(&shared, &script);
        tokio::time::sleep(Duration::from_secs(20)).await;
        assert_eq!(shared.status().state, "connected");
        first_closer.send(Closed::Eof).unwrap();
        tokio::time::sleep(Duration::from_secs(30)).await;
        assert_eq!(shared.status().state, "connected");
        second_closer.send(Closed::Reset).unwrap();
        tokio::time::sleep(Duration::from_secs(30)).await;
        task.abort();

        let lines = lines(&shared);
        let summary: Vec<(String, String, String)> = lines
            .iter()
            .map(|l| {
                (
                    l["level"].as_str().unwrap().to_owned(),
                    l["event"].as_str().unwrap().to_owned(),
                    l["reason"]
                        .as_str()
                        .or(l["code"].as_str())
                        .unwrap_or("")
                        .to_owned(),
                )
            })
            .collect();
        let expected = [
            ("warn", "plugin_server_disconnected", "reset"),
            ("warn", "plugin_server_disconnected", "socket_unsafe"),
            ("error", "plugin_server_incompatible", "PLUGIN_INVALID"),
            ("info", "plugin_server_connected", ""),
            ("warn", "plugin_server_disconnected", "eof"),
            ("info", "plugin_server_connected", ""),
            ("warn", "plugin_server_disconnected", "reset"),
        ]
        .map(|(a, b, c)| (a.to_owned(), b.to_owned(), c.to_owned()));
        assert_eq!(summary, expected, "{lines:?}");
        // Every line names the server and nothing else of it; a retry delay
        // is only on the disconnect lines, within the backoff's range.
        for line in &lines {
            assert_eq!(line["server"], "s");
            if line["event"] == "plugin_server_disconnected" {
                assert!(line["retry_in_ms"].as_u64().unwrap() <= 5000, "{line}");
            }
        }
        assert_eq!(shared.status().reconnects, 1);
    }

    #[tokio::test(start_paused = true)]
    async fn a_handshake_that_finds_the_same_failure_writes_no_new_line() {
        let shared = Shared::new(def(1000));
        let script = Script::new(vec![Step::Fail(DOWN), Step::Fail(DOWN), Step::Fail(DOWN)]);
        let task = manager(&shared, &script);
        tokio::time::sleep(Duration::from_millis(1)).await;
        assert_eq!(names(&shared), ["plugin_server_disconnected"]);
        // Each handshake retries at once and finds the server still down.
        for round in 2..=3 {
            let before = tokio::time::Instant::now();
            let result = shared.handshake(Duration::from_secs(1)).await;
            assert_eq!(result.unwrap_err(), DOWN);
            assert_eq!(script.count.load(Ordering::Relaxed), round);
            assert_eq!(
                script.calls()[round - 1],
                before,
                "the retry did not wait for the backoff"
            );
        }
        task.abort();
        assert_eq!(names(&shared), ["plugin_server_disconnected"]);
        assert_eq!(shared.status().last_error_code, Some("unreachable"));
    }

    #[tokio::test(start_paused = true)]
    async fn a_lost_connection_shows_down_in_the_status_with_its_error() {
        let (closer, closed) = oneshot::channel();
        let shared = Shared::new(def(1000));
        let script = Script::new(vec![Step::Up(closed)]);
        let task = manager(&shared, &script);
        tokio::time::sleep(Duration::from_millis(1)).await;
        let up = shared.status();
        assert_eq!(
            (up.state, up.up, up.last_error_code),
            ("connected", true, None)
        );
        assert!(up.connected_at_ms.is_some());
        closer.send(Closed::Reset).unwrap();
        tokio::time::sleep(Duration::from_millis(1)).await;
        let down = shared.status();
        assert_eq!(
            (
                down.state,
                down.up,
                down.last_error_code,
                down.connected_at_ms
            ),
            ("connecting", false, Some("unreachable"), None)
        );
        assert!(shared.channel.borrow().is_none());
        task.abort();
    }

    #[tokio::test]
    async fn dropping_a_connected_client_writes_a_shutdown_line() {
        let client = PythonPluginClient::start(def(1000));
        let shared = Arc::clone(client.shared());
        // Nothing connected: nothing to report.
        drop(client);
        assert!(!names(&shared).contains(&"plugin_server_disconnected".to_owned()));
        let client = PythonPluginClient::start(def(1000));
        let shared = Arc::clone(client.shared());
        shared.channel.send_replace(Some(lazy_channel()));
        drop(client);
        let line = lines(&shared)
            .into_iter()
            .find(|l| l["event"] == "plugin_server_disconnected" && l["reason"] == "shutdown");
        assert!(line.is_some(), "{:?}", lines(&shared));
    }

    // ---- the call path -------------------------------------------------

    fn ms(n: u64) -> Duration {
        Duration::from_millis(n)
    }

    /// One slot, a queue of four, the given queue timeout and threshold.
    fn call_def(queue_timeout_ms: u32, threshold: u32) -> CompiledPluginServer {
        CompiledPluginServer {
            max_in_flight: 1,
            queue_capacity: 4,
            queue_timeout_ms,
            circuit_failure_threshold: threshold,
            ..def(10_000)
        }
    }

    fn plugin_binding() -> CompiledPythonPlugin {
        CompiledPythonPlugin {
            id: "p".into(),
            server: "s".into(),
            server_index: 0,
            plugin: "enrich".into(),
            config_json: b"{}".to_vec(),
            input_headers: Vec::new(),
            owned_headers: Vec::new(),
            deadline_ms: 200,
            failure_mode: gateway_config::FailureMode::Closed,
            allow_reject: false,
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_queued_call_waits_no_longer_than_the_route_has_left() {
        let shared = Shared::new(call_def(1000, 1));
        let _held = shared.gate.acquire(Duration::ZERO).await.unwrap();
        let began = tokio::time::Instant::now();
        let e = shared.admit(ms(200), Some(ms(30))).await.unwrap_err();
        assert_eq!(e, CallError::ROUTE_TIMEOUT);
        assert_eq!(began.elapsed(), ms(30));
        // Not the server's fault: nothing was counted.
        assert_eq!(shared.lock_circuit().state(), State::Closed);
        assert_eq!(shared.gate.queue_depth(), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn a_wait_that_ends_at_the_queue_timeout_is_overloaded() {
        let shared = Shared::new(call_def(50, 1));
        let _held = shared.gate.acquire(Duration::ZERO).await.unwrap();
        for route_left in [None, Some(ms(5000))] {
            let began = tokio::time::Instant::now();
            let e = shared.admit(ms(200), route_left).await.unwrap_err();
            assert_eq!(e, CallError::OVERLOADED, "{route_left:?}");
            assert_eq!(began.elapsed(), ms(50), "{route_left:?}");
        }
        assert_eq!(shared.lock_circuit().state(), State::Closed);
    }

    #[tokio::test(start_paused = true)]
    async fn a_full_queue_is_overloaded_at_once_even_with_a_short_route() {
        let shared = Shared::new(CompiledPluginServer {
            queue_capacity: 0,
            ..call_def(1000, 1)
        });
        let _held = shared.gate.acquire(Duration::ZERO).await.unwrap();
        let began = tokio::time::Instant::now();
        let e = shared.admit(ms(200), Some(ms(30))).await.unwrap_err();
        assert_eq!(e, CallError::OVERLOADED);
        assert_eq!(began.elapsed(), Duration::ZERO);
    }

    #[tokio::test(start_paused = true)]
    async fn a_queued_call_that_gets_its_slot_uses_only_the_budget_left() {
        for (route_left, expected) in [
            (Some(ms(100)), ms(80)),
            (Some(ms(1000)), ms(200)),
            (None, ms(200)),
        ] {
            let shared = Shared::new(call_def(1000, 1));
            let held = shared.gate.acquire(Duration::ZERO).await.unwrap();
            let waiter = {
                let shared = Arc::clone(&shared);
                tokio::spawn(async move {
                    shared
                        .admit(ms(200), route_left)
                        .await
                        .map(|(_permit, budget)| budget)
                })
            };
            tokio::time::sleep(ms(20)).await;
            drop(held);
            assert_eq!(waiter.await.unwrap().unwrap(), expected, "{route_left:?}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_slot_that_comes_when_the_route_is_spent_is_a_route_timeout() {
        let shared = Shared::new(call_def(1000, 1));
        let held = shared.gate.acquire(Duration::ZERO).await.unwrap();
        let waiter = {
            let shared = Arc::clone(&shared);
            tokio::spawn(async move { shared.admit(ms(200), Some(ms(30))).await.map(|_| ()) })
        };
        // 1 ms of the route is left: less than any RPC is worth.
        tokio::time::sleep(ms(29)).await;
        drop(held);
        assert_eq!(waiter.await.unwrap().unwrap_err(), CallError::ROUTE_TIMEOUT);
        assert_eq!(shared.gate.in_flight(), 0);
        assert_eq!(shared.lock_circuit().state(), State::Closed);
    }

    #[tokio::test(start_paused = true)]
    async fn a_call_queued_before_the_circuit_opened_sends_nothing_once_it_has_a_slot() {
        let shared = Shared::new(call_def(1000, 1));
        let held = shared.gate.acquire(Duration::ZERO).await.unwrap();
        let waiter = {
            let shared = Arc::clone(&shared);
            tokio::spawn(async move { shared.admit(ms(200), None).await.map(|_| ()) })
        };
        tokio::time::sleep(ms(10)).await;
        shared.lock_circuit().record_failure(Instant::now());
        assert_eq!(shared.lock_circuit().state(), State::Open);
        drop(held);
        assert_eq!(waiter.await.unwrap().unwrap_err(), CallError::UNAVAILABLE);
        assert_eq!(shared.gate.in_flight(), 0);
    }

    #[tokio::test]
    async fn a_route_with_no_time_left_fails_at_once_and_touches_nothing() {
        let client = PythonPluginClient::start(call_def(5, 1));
        let b = plugin_binding();
        for left in [Duration::ZERO, ms(1)] {
            let e = client
                .call(&b, ExecuteRequest::default(), Some(left))
                .await
                .result
                .unwrap_err();
            assert_eq!(e, CallError::ROUTE_TIMEOUT, "{left:?}");
        }
        assert_eq!(client.status().circuit, State::Closed);
        assert_eq!(client.status().in_flight, 0);
        // With time left but no connection the call is a counted failure.
        let e = client
            .call(&b, ExecuteRequest::default(), Some(ms(100)))
            .await
            .result
            .unwrap_err();
        assert_eq!(e, CallError::UNAVAILABLE);
        assert_eq!(client.status().circuit, State::Open);
    }

    #[tokio::test]
    async fn only_a_success_resets_the_count_and_an_uncounted_failure_leaves_it() {
        let ok = Ok(Decision::Continue(Vec::new()));
        let counted = Err(CallError::TIMEOUT);
        let refused = Err(CallError::OVERLOADED);
        let invalid = Err(CallError::failed(PluginError::GrpcOther, false));

        let shared = Shared::new(call_def(5, 2));
        shared.settle(&counted);
        shared.settle(&refused);
        shared.settle(&invalid);
        assert_eq!(shared.lock_circuit().state(), State::Closed);
        shared.settle(&counted);
        assert_eq!(shared.lock_circuit().state(), State::Open);

        let shared = Shared::new(call_def(5, 2));
        shared.settle(&counted);
        shared.settle(&ok);
        shared.settle(&counted);
        assert_eq!(shared.lock_circuit().state(), State::Closed);
    }

    fn logged(shared: &Shared, event: &str) -> usize {
        shared
            .written
            .lock()
            .unwrap()
            .iter()
            .filter(|line| line["event"] == event)
            .count()
    }

    #[tokio::test]
    async fn a_task_that_panicked_or_was_cancelled_reports_nothing_to_the_circuit() {
        type Task = JoinHandle<Result<ExecuteResponse, CallError>>;
        let shared = Shared::new(call_def(5, 2));
        shared.settle(&Err(CallError::TIMEOUT));

        let panicked: Task = runtime().spawn(async {
            let numbers: Vec<u8> = Vec::new();
            // Out of bounds on purpose: the call task panics.
            let _ = numbers[std::hint::black_box(1)];
            Ok(ExecuteResponse::default())
        });
        let e = shared
            .finish(panicked, &plugin_binding())
            .await
            .unwrap_err();
        assert_eq!(
            (e.code, e.error, e.counted),
            ("plugin_failed", PluginError::GrpcOther, false)
        );
        assert_eq!(logged(&shared, "plugin_client_fault"), 1);

        let cancelled: Task = runtime().spawn(std::future::pending());
        cancelled.abort();
        assert!(shared.finish(cancelled, &plugin_binding()).await.is_err());
        // A fault repeats for every call: the line is written once per client.
        assert_eq!(logged(&shared, "plugin_client_fault"), 1);

        // Neither reset the count of the first failure: one more opens it.
        assert_eq!(shared.lock_circuit().state(), State::Closed);
        shared.settle(&Err(CallError::TIMEOUT));
        assert_eq!(shared.lock_circuit().state(), State::Open);
    }

    #[test]
    fn the_rpc_header_carries_the_budget_plus_five_milliseconds() {
        let sent = rpc_request(ExecuteRequest::default(), ms(200));
        let mut expected = tonic::Request::new(());
        expected.set_timeout(ms(205));
        let header = sent.metadata().get("grpc-timeout");
        assert!(header.is_some());
        assert_eq!(header, expected.metadata().get("grpc-timeout"));
    }
}
