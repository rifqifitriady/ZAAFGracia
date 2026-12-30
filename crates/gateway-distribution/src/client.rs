//! The distribution client (spec §4, §5, §10): one mTLS `Connect` stream at a
//! time on the `managed-client` thread (its own current-thread tokio
//! runtime), snapshots applied on the `managed-apply` thread, heartbeats every
//! 10 s while an apply runs, reconnect with backoff. A panic on the client
//! thread restarts the client after the same backoff (see `spawn_with`).
//!
//! `Fencing` holds every decision that needs no I/O and is unit-tested; the
//! async loop only moves messages. No lock is held across an `.await`, and
//! nothing here writes to stderr: every line goes through `Events`.

use std::convert::Infallible;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use tokio::sync::{mpsc, oneshot};
use tokio_stream::wrappers::ReceiverStream;
use tonic::transport::{Channel, Endpoint};

use crate::backoff::{self, Backoff};
use crate::bootstrap::Bootstrap;
use crate::cache::{self, Cache};
use crate::connector::{HandshakeError, OpenSslConnector, ssl_connector};
use crate::envelope::{
    self, ApplyFailure, MAX_PAYLOAD_BYTES, PAYLOAD_FORMAT, RevisionKey, VerifiedSnapshot,
    errors_to_proto,
};
use crate::fence::{self, Fence, GENERATION_CONFLICT};
use crate::identity::{self, Identity, now_ms};
use crate::proto::configuration_service_client::ConfigurationServiceClient;
use crate::proto::{self, ApplyStatus, control_message, node_message};
use crate::source::SourceKind;
use crate::staleness::Staleness;
use crate::status::ManagedStatus;

pub const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(10);
/// Nothing received for this long ends the stream (also right after Hello).
pub const IDLE_TIMEOUT: Duration = Duration::from_secs(30);
pub const DECODE_CAP: usize = 8 * 1024 * 1024;
pub const ENCODE_CAP: usize = 256 * 1024;
/// TCP, TLS and the HTTP/2 handshake together.
const CHANNEL_TIMEOUT: Duration = Duration::from_secs(15);
/// `last_error` after the client failed (a panic on its thread): the node
/// keeps serving its active revision, and the client restarts after the
/// reconnect backoff (see `spawn_with`).
pub const CLIENT_FAILED: &str = "CLIENT_FAILED the distribution client failed";
/// The client thread's name. The embedding process's panic hook can use it
/// to log a client panic as such (its line carries the location; the
/// client's own `managed_client_failed` line carries the retry).
pub const CLIENT_THREAD: &str = "managed-client";
/// The thread that runs `Apply::apply`, one snapshot at a time. A panic there
/// is caught and NACKed `INTERNAL`; the embedding process's panic hook can use
/// the name to log it as such.
pub const APPLY_THREAD: &str = "managed-apply";
/// Outbound messages buffered for the RPC. Sends never wait: a full queue
/// means the control plane stopped reading, and the stream is ended.
const OUTBOUND: usize = 16;

/// What applying a snapshot gave.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ApplyOutcome {
    Applied,
    Rejected(Vec<ApplyFailure>),
}

/// The gateway side of an apply (implemented in `apps/gatewayd/src/managed.rs`).
/// Called on the `managed-apply` thread only; may block for a long time.
/// The payload it gets is never larger than `MAX_PAYLOAD_BYTES` (4 MiB).
pub trait Apply: Send + Sync + 'static {
    fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome;

    /// A snapshot the node loaded from its own cache at start-up. It differs
    /// from `apply` only where a snapshot sent on the stream may wait for
    /// something the cache cannot supply (the key sets of a configuration
    /// that declares any: the control plane sends those after it connects).
    fn apply_cached(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
        self.apply(snapshot)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventLevel {
    Error,
    Warn,
    Info,
    Debug,
}

/// Where the client writes its event lines (`gatewayd` routes them through
/// its level-filtered event queue). Called on the client thread; it must
/// not block.
pub type Events = Arc<dyn Fn(EventLevel, &'static str, Value) + Send + Sync>;

pub struct ClientConfig {
    pub bootstrap: Bootstrap,
    /// The identity loaded at startup; its node id is fixed for the process.
    pub identity: Identity,
    /// `gatewayd`'s `CARGO_PKG_VERSION`.
    pub runtime_version: String,
    /// The enforced capability list of `/v1/status`.
    pub capabilities: Vec<String>,
    /// The anchor and limit of C3 §10.6; every received message is contact.
    pub staleness: Arc<Staleness>,
    /// `snapshot.v1` is written here after each applied control-plane
    /// snapshot, before its ACK; `None` with `cache.enabled: false`.
    pub cache: Option<Arc<Cache>>,
    pub startup: Startup,
}

/// What the cache gave startup (C3 spec §10.4).
#[derive(Debug, Default)]
pub struct Startup {
    /// The intact cache's revision: the fencing floor.
    pub floor: Option<RevisionKey>,
    /// The servable cache: applied when `wait` ends with no control-plane
    /// snapshot, or at once after a permanent NACK of its own source.
    pub cached: Option<VerifiedSnapshot>,
    pub wait: Duration,
}

impl Startup {
    /// What the cache load guarantees, enforced here so a wiring slip can
    /// never open a rollback: the servable cache is also intact, so its
    /// revision is the floor. A cache without a floor gets its own revision
    /// as the floor. When both are set and differ, the floor never goes
    /// down (fail-closed): a cache above it by fencing order raises it; a
    /// cache below it, with other content at the same generation, or from
    /// another source is not served, because serving it would move the
    /// floor down or sideways (`finish_cached` makes it the floor).
    fn settled(self) -> Self {
        let Startup {
            floor,
            cached,
            wait,
        } = self;
        let (floor, cached) = match (floor, cached) {
            (None, Some(cached)) => (Some(cached.revision.clone()), Some(cached)),
            (Some(floor), Some(cached)) if floor != cached.revision => {
                if fence::decide(Some(&floor), false, &cached.revision) == Fence::Accept {
                    (Some(cached.revision.clone()), Some(cached))
                } else {
                    (Some(floor), None)
                }
            }
            (floor, cached) => (floor, cached),
        };
        Startup {
            floor,
            cached,
            wait,
        }
    }
}

/// NACK codes the distributor retries (C2 D3); they keep the startup wait.
/// `CREDENTIALS_PENDING`: a declared key set has not arrived yet; the
/// distributor sends it on the same stream and offers the configuration again.
pub const TEMPORARY: [&str; 4] = [
    "RELOAD_BUSY",
    "PREPARE_TIMEOUT",
    "NOT_READY",
    "CREDENTIALS_PENDING",
];
/// NACK codes of an envelope that never reached fencing: such a snapshot
/// does not count as arrived (C3 spec §10.4 step 2).
const ENVELOPE_CODES: [&str; 10] = [
    envelope::ENVELOPE_INVALID,
    envelope::PAYLOAD_FORMAT_UNSUPPORTED,
    envelope::PAYLOAD_TOO_LARGE,
    envelope::PAYLOAD_DIGEST_MISMATCH,
    envelope::SECRETS_UNSUPPORTED,
    envelope::SECRET_INVALID,
    envelope::SECRET_TOO_LARGE,
    envelope::SECRET_DIGEST_MISMATCH,
    envelope::SECRETS_DIGEST_MISMATCH,
    envelope::RUNTIME_TOO_OLD,
];

/// What to do with one received snapshot.
#[derive(Debug)]
pub enum Step {
    /// Hand it to the pipeline.
    Apply(VerifiedSnapshot),
    /// Answer at once (NACK, or ACK of a duplicate).
    Reply(proto::ApplyResult),
}

/// The node's fencing state (C3 spec §10.3): the floor F (the revision
/// this process serves, or after a restart the intact cache's revision) and
/// whether a revision of this process serves.
pub struct Fencing {
    node_id: String,
    capabilities: Vec<String>,
    runtime_version: String,
    /// Which source this node takes its configuration from.
    source: SourceKind,
    floor: Option<RevisionKey>,
    serving: bool,
}

/// `attempted_snapshot_id` is cut to this many characters.
pub const MAX_ATTEMPTED_CHARS: usize = 128;
/// Room for the `NodeMessage` field header around an `ApplyResult`.
const FRAME_SLACK: usize = 16;

fn result(
    node_id: &str,
    attempted: &str,
    ack: bool,
    active: Option<&RevisionKey>,
    errors: &[ApplyFailure],
) -> proto::ApplyResult {
    let mut reply = proto::ApplyResult {
        node_id: node_id.to_string(),
        attempted_snapshot_id: attempted.chars().take(MAX_ATTEMPTED_CHARS).collect(),
        status: if ack {
            ApplyStatus::Ack
        } else {
            ApplyStatus::Nack
        } as i32,
        active_revision: active.map(RevisionKey::to_proto),
        errors: errors_to_proto(errors),
    };
    // Trailing errors go until the message fits the encode cap,
    // so a NACK is never refused by the client's own transport.
    while !reply.errors.is_empty() && prost::Message::encoded_len(&reply) + FRAME_SLACK > ENCODE_CAP
    {
        reply.errors.pop();
    }
    reply
}

fn fence_failure(code: &'static str) -> ApplyFailure {
    let (pointer, message) = match code {
        fence::SOURCE_CHANGED => (
            "/revision/source_id",
            "the snapshot is from another deployment set; moving a node needs a restart",
        ),
        fence::EPOCH_STALE => (
            "/revision/epoch",
            "the snapshot's epoch is older than the active one",
        ),
        fence::GENERATION_STALE => (
            "/revision/generation",
            "the snapshot's generation is older than the active one",
        ),
        _ => (
            "/revision/payload_sha256",
            "the active revision has the same generation with other content",
        ),
    };
    ApplyFailure::new(code, pointer, message)
}

impl Fencing {
    pub fn new(node_id: &str, capabilities: Vec<String>, runtime_version: &str) -> Self {
        Self {
            node_id: node_id.to_string(),
            capabilities,
            runtime_version: runtime_version.to_string(),
            source: SourceKind::default(),
            floor: None,
            serving: false,
        }
    }

    /// The source the node is configured for (default: the control plane).
    pub fn with_source(mut self, source: SourceKind) -> Self {
        self.source = source;
        self
    }

    /// Starts from the intact cache's revision (C3 spec §10.4 step 1): it
    /// fences, but nothing serves it yet.
    pub fn with_floor(mut self, floor: Option<RevisionKey>) -> Self {
        self.floor = floor;
        self
    }

    /// The revision this process serves: what Hello and every ApplyResult
    /// report. Never the persisted floor alone.
    pub fn active(&self) -> Option<&RevisionKey> {
        self.floor.as_ref().filter(|_| self.serving)
    }

    pub fn floor(&self) -> Option<&RevisionKey> {
        self.floor.as_ref()
    }

    pub fn is_serving(&self) -> bool {
        self.serving
    }

    /// Envelope checks (including the 4 MiB cap), then fencing, then the
    /// capability check (spec §6).
    pub fn on_snapshot(&self, snapshot: proto::Snapshot, events: &Events) -> Step {
        let attempted = snapshot
            .revision
            .as_ref()
            .map(|r| r.snapshot_id.clone())
            .unwrap_or_default();
        let verified = match envelope::verify_for(snapshot, &self.runtime_version, self.source) {
            Ok(verified) => verified,
            Err(errors) => {
                return Step::Reply(result(
                    &self.node_id,
                    &attempted,
                    false,
                    self.active(),
                    &errors,
                ));
            }
        };
        match fence::decide(self.floor(), self.serving, &verified.revision) {
            Fence::Duplicate => {
                Step::Reply(result(&self.node_id, &attempted, true, self.active(), &[]))
            }
            Fence::Reject(code) => {
                if code == GENERATION_CONFLICT {
                    let active = self.floor().map(RevisionKey::sha_hex);
                    events(
                        EventLevel::Error,
                        "generation_conflict",
                        json!({
                            "snapshot_id": attempted,
                            "active_sha256": active,
                            "incoming_sha256": verified.revision.sha_hex(),
                            // The payloads can be equal while the bundles are not.
                            "bundle_differs": self
                                .floor()
                                .is_some_and(|f| f.secrets_sha256 != verified.revision.secrets_sha256),
                        }),
                    );
                }
                Step::Reply(result(
                    &self.node_id,
                    &attempted,
                    false,
                    self.active(),
                    &[fence_failure(code)],
                ))
            }
            Fence::Accept | Fence::Moved => {
                if self
                    .floor()
                    .is_some_and(|f| f.source_id != verified.revision.source_id)
                {
                    events(
                        EventLevel::Warn,
                        "source_changed",
                        json!({ "snapshot_id": attempted, "from": self.floor().map(|f| f.source_id.clone()), "to": verified.revision.source_id }),
                    );
                }
                let missing = envelope::missing_capabilities(
                    &verified.required_capabilities,
                    &self.capabilities,
                );
                if missing.is_empty() {
                    Step::Apply(verified)
                } else {
                    Step::Reply(result(
                        &self.node_id,
                        &attempted,
                        false,
                        self.active(),
                        &missing,
                    ))
                }
            }
        }
    }

    /// Records the pipeline's outcome; only an applied snapshot moves the
    /// floor, and from then on this process serves.
    pub fn on_outcome(
        &mut self,
        revision: &RevisionKey,
        outcome: &ApplyOutcome,
    ) -> proto::ApplyResult {
        let id = &revision.snapshot_id;
        match outcome {
            ApplyOutcome::Applied => {
                self.floor = Some(revision.clone());
                self.serving = true;
                result(&self.node_id, id, true, self.active(), &[])
            }
            ApplyOutcome::Rejected(errors) => {
                result(&self.node_id, id, false, self.active(), errors)
            }
        }
    }

    pub fn hello(&self) -> proto::NodeMessage {
        proto::NodeMessage {
            payload: Some(node_message::Payload::Hello(proto::Hello {
                node_id: self.node_id.clone(),
                deployment_set_id: String::new(),
                runtime_version: self.runtime_version.clone(),
                supported_payload_formats: vec![PAYLOAD_FORMAT.to_string()],
                capabilities: self.capabilities.clone(),
                active_revision: self.active().map(RevisionKey::to_proto),
                credential_state: crate::credentials::hello_state(
                    gateway_policy::registry::credential_registry(),
                ),
            })),
        }
    }
}

/// gRPC status names as the spec writes them.
pub fn code_name(code: tonic::Code) -> &'static str {
    use tonic::Code::*;
    match code {
        Ok => "OK",
        Cancelled => "CANCELLED",
        Unknown => "UNKNOWN",
        InvalidArgument => "INVALID_ARGUMENT",
        DeadlineExceeded => "DEADLINE_EXCEEDED",
        NotFound => "NOT_FOUND",
        AlreadyExists => "ALREADY_EXISTS",
        PermissionDenied => "PERMISSION_DENIED",
        ResourceExhausted => "RESOURCE_EXHAUSTED",
        FailedPrecondition => "FAILED_PRECONDITION",
        Aborted => "ABORTED",
        OutOfRange => "OUT_OF_RANGE",
        Unimplemented => "UNIMPLEMENTED",
        Internal => "INTERNAL",
        Unavailable => "UNAVAILABLE",
        DataLoss => "DATA_LOSS",
        Unauthenticated => "UNAUTHENTICATED",
    }
}

/// The apply thread's step for one snapshot: the 4 MiB cap is enforced
/// here again, so `Apply::apply` (and `Reloader::apply_bytes` behind it)
/// never sees a larger payload, and a panic becomes an `INTERNAL` NACK.
fn run_apply(apply: &dyn Apply, snapshot: &VerifiedSnapshot, origin: Origin) -> ApplyOutcome {
    if snapshot.payload.len() > MAX_PAYLOAD_BYTES {
        return ApplyOutcome::Rejected(vec![ApplyFailure::new(
            envelope::PAYLOAD_TOO_LARGE,
            "/runtime_config_json",
            "the payload is larger than 4194304 bytes",
        )]);
    }
    catch_unwind(AssertUnwindSafe(|| match origin {
        Origin::ControlPlane => apply.apply(snapshot),
        Origin::Cache => apply.apply_cached(snapshot),
    }))
    .unwrap_or_else(|_| {
        ApplyOutcome::Rejected(vec![ApplyFailure::new(
            "INTERNAL",
            "",
            "the apply failed unexpectedly",
        )])
    })
}

/// The stream timers; the constants in production, shorter in tests.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Timing {
    pub(crate) heartbeat: Duration,
    pub(crate) idle: Duration,
    /// A stream open this long (after Hello was answered) resets backoff.
    pub(crate) stable: Duration,
}

impl Default for Timing {
    fn default() -> Self {
        Self {
            heartbeat: HEARTBEAT_INTERVAL,
            idle: IDLE_TIMEOUT,
            stable: backoff::STABLE_STREAM,
        }
    }
}

enum Command {
    Reconnect,
    Shutdown,
}

/// Why a stream ended.
enum End {
    /// Never opened: connect, TLS or the RPC itself failed.
    Failed(String, EventLevel),
    /// Opened, then ended.
    Closed(String, EventLevel),
    /// The cache now serves: reconnect at once so Hello reports it.
    Reconnect,
    /// SIGHUP: reconnect at once, and retry a failed cache apply.
    Retry,
    Shutdown,
}

fn command_end(command: Option<Command>) -> End {
    match command {
        Some(Command::Reconnect) => End::Retry,
        Some(Command::Shutdown) | None => End::Shutdown,
    }
}

/// The running client. `reconnect_now` is SIGHUP's action.
pub struct ClientHandle {
    commands: mpsc::UnboundedSender<Command>,
    threads: std::sync::Mutex<Vec<JoinHandle<()>>>,
}

impl ClientHandle {
    /// Closes the current stream and reconnects at once with the backoff
    /// reset; the identity is re-read on that attempt.
    pub fn reconnect_now(&self) {
        let _ = self.commands.send(Command::Reconnect);
    }

    /// Closes the stream and waits at most `within` for the `managed-client`
    /// thread (and an idle `managed-apply` thread) to end. True when both
    /// ended; an apply still running is left to finish on its own.
    pub fn shutdown(&self, within: Duration) -> bool {
        let _ = self.commands.send(Command::Shutdown);
        let deadline = Instant::now() + within;
        let threads = std::mem::take(&mut *self.threads.lock().unwrap_or_else(|e| e.into_inner()));
        let mut ended = true;
        for thread in threads {
            while !thread.is_finished() && Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(5));
            }
            if thread.is_finished() {
                let _ = thread.join();
            } else {
                ended = false;
            }
        }
        ended
    }
}

/// Where a snapshot handed to the apply thread came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Origin {
    ControlPlane,
    Cache,
}

type Job = (VerifiedSnapshot, Origin, oneshot::Sender<ApplyOutcome>);

/// After an applied control-plane snapshot, on the apply thread and before
/// the outcome goes back (so the ACK follows the write): `snapshot.v1`. A
/// failure is logged and counted, never turned into a NACK (C3 §10.2).
fn record(cache: &Cache, snapshot: &VerifiedSnapshot, status: &ManagedStatus, events: &Events) {
    let generation = snapshot.revision.generation;
    match cache.store(snapshot) {
        Ok(stored_at_ms) => {
            status.cache_written(generation, stored_at_ms);
            events(
                EventLevel::Debug,
                "cache_written",
                json!({ "generation": generation, "stored_at_ms": stored_at_ms }),
            );
        }
        Err(error) => {
            let kind = error.kind().to_string();
            status.cache_write_failed(now_ms() as i64, &kind);
            events(
                EventLevel::Error,
                "cache_write_failed",
                json!({ "io": kind }),
            );
        }
    }
}

/// Starts the `managed-apply` and `managed-client` threads.
pub fn spawn(
    config: ClientConfig,
    apply: Arc<dyn Apply>,
    events: Events,
    status: Arc<ManagedStatus>,
) -> std::io::Result<ClientHandle> {
    spawn_with(config, apply, events, status, Timing::default())
}

pub(crate) fn spawn_with(
    config: ClientConfig,
    apply: Arc<dyn Apply>,
    events: Events,
    status: Arc<ManagedStatus>,
    timing: Timing,
) -> std::io::Result<ClientHandle> {
    let (jobs_tx, jobs_rx) = std::sync::mpsc::channel::<Job>();
    let cache = config.cache.clone();
    let (apply_status, apply_events) = (Arc::clone(&status), Arc::clone(&events));
    // Ends when the client thread drops `jobs_tx` and no apply is running.
    let applier = std::thread::Builder::new()
        .name(APPLY_THREAD.into())
        .spawn(move || {
            while let Ok((snapshot, origin, reply)) = jobs_rx.recv() {
                let outcome = run_apply(apply.as_ref(), &snapshot, origin);
                if let (ApplyOutcome::Applied, Origin::ControlPlane, Some(cache)) =
                    (&outcome, origin, &cache)
                {
                    record(cache, &snapshot, &apply_status, &apply_events);
                }
                let _ = reply.send(outcome);
            }
        })?;
    let (commands, mut commands_rx) = mpsc::unbounded_channel();
    let client = std::thread::Builder::new()
        .name(CLIENT_THREAD.into())
        .spawn(move || {
            let mut config = config;
            let startup = std::mem::take(&mut config.startup).settled();
            let cached_source = startup
                .cached
                .as_ref()
                .map(|cached| cached.revision.source_id.clone());
            let mut client = Client {
                fencing: Fencing::new(
                    &config.identity.node_id,
                    config.capabilities.clone(),
                    &config.runtime_version,
                )
                .with_source(config.bootstrap.source)
                .with_floor(startup.floor),
                fallback: match startup.cached {
                    Some(snapshot) => Fallback::Waiting {
                        snapshot,
                        deadline: Instant::now() + startup.wait,
                        held: false,
                        early: false,
                    },
                    None => Fallback::None,
                },
                config,
                trust: Vec::new(),
                events,
                status,
                jobs: jobs_tx,
                backoff: Backoff::from_entropy().with_stable(timing.stable),
                timing,
                pending: None,
                stream_id: 0,
                opened: None,
                cached_source,
                ruled_out: false,
            };
            // Before the first snapshot serves, the gateway's panic hook
            // exits the process on a panic here (a dead client would strand
            // the node). Once serving, a panic is caught: the node keeps
            // serving its revision and the client restarts, on a fresh
            // runtime, after the reconnect backoff. The crash counts as an
            // ended stream, so consecutive crashes wait longer and only a
            // stable stream resets the count (spec §10).
            let mut resume = None;
            loop {
                let runtime = match tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                {
                    Ok(runtime) => runtime,
                    Err(_) => return client.stopped(),
                };
                let ran = catch_unwind(AssertUnwindSafe(|| {
                    runtime.block_on(client.run(&mut commands_rx, resume))
                }));
                // Drops whatever the crashed run left on the runtime.
                drop(runtime);
                if ran.is_ok() {
                    return;
                }
                resume = Some(client.crashed());
            }
        })?;
    Ok(ClientHandle {
        commands,
        threads: std::sync::Mutex::new(vec![client, applier]),
    })
}

/// What an outcome is recorded against: the snapshot without its payload,
/// which moved to the apply thread (no second copy of up to 4 MiB).
struct Attempt {
    deployment_set_id: String,
    revision: RevisionKey,
    max_stale_seconds: u64,
    origin: Origin,
    /// Ids and versions of the bundle (no values).
    secret_pins: Vec<(String, String)>,
}

impl Attempt {
    fn of(verified: &VerifiedSnapshot, origin: Origin) -> Self {
        Self {
            deployment_set_id: verified.deployment_set_id.clone(),
            revision: verified.revision.clone(),
            max_stale_seconds: verified.max_stale_seconds,
            origin,
            secret_pins: verified
                .secrets
                .iter()
                .map(|e| (e.id.clone(), e.version.clone()))
                .collect(),
        }
    }
}

/// The cache fallback of C3 spec §10.4 steps 2–4.
enum Fallback {
    /// No servable cache, the cache was used, or another source ruled it out.
    None,
    /// The servable cache, applied at `deadline` unless a control-plane
    /// snapshot arrived (`held` while it applies). `early`: a permanent
    /// NACK of its own source moved the deadline to now.
    Waiting {
        snapshot: VerifiedSnapshot,
        deadline: Instant,
        held: bool,
        early: bool,
    },
    /// Handed to the apply thread; kept for a SIGHUP retry.
    Applying(VerifiedSnapshot),
    /// Its apply failed; SIGHUP retries it while nothing serves.
    Failed(VerifiedSnapshot),
}

impl Fallback {
    /// A permanent NACK of the cache's own source: serve it now.
    fn now(&mut self) {
        if let Fallback::Waiting {
            deadline,
            held,
            early,
            ..
        } = self
        {
            *deadline = Instant::now();
            *held = false;
            *early = true;
        }
    }
}

/// Resolves when the cache is due; never while an apply is pending.
async fn fallback_due(fallback: &Fallback, pending: bool) {
    match fallback {
        Fallback::Waiting {
            deadline,
            held: false,
            ..
        } if !pending => tokio::time::sleep_until((*deadline).into()).await,
        _ => std::future::pending().await,
    }
}

/// The one apply in flight, and the stream its snapshot came on.
struct Pending {
    attempt: Attempt,
    outcome: oneshot::Receiver<ApplyOutcome>,
    stream_id: u64,
}

/// Resolves with the pending apply's outcome; never, when none is pending.
async fn next_outcome(pending: &mut Option<Pending>) -> ApplyOutcome {
    match pending.as_mut() {
        Some(pending) => (&mut pending.outcome).await.unwrap_or_else(|_| {
            ApplyOutcome::Rejected(vec![ApplyFailure::new(
                "INTERNAL",
                "",
                "the apply thread stopped",
            )])
        }),
        None => std::future::pending().await,
    }
}

/// An open `Connect` stream. `_rpc` keeps the channel alive.
struct Open {
    _rpc: ConfigurationServiceClient<Channel>,
    inbound: tonic::Streaming<proto::ControlMessage>,
    tx: mpsc::Sender<proto::NodeMessage>,
}

struct Client {
    config: ClientConfig,
    trust: Vec<openssl::x509::X509>,
    fencing: Fencing,
    events: Events,
    status: Arc<ManagedStatus>,
    jobs: std::sync::mpsc::Sender<Job>,
    /// Kept across streams and across restarts after a panic.
    backoff: Backoff,
    timing: Timing,
    /// Kept across streams: an apply outlives the stream that started it,
    /// and its outcome still moves the active revision.
    pending: Option<Pending>,
    /// Number of the stream opened last (1, 2, ...).
    stream_id: u64,
    /// When the current stream's Hello was answered; `None` between streams.
    opened: Option<Instant>,
    fallback: Fallback,
    /// The servable cache's source, for the whole process (not only while
    /// it waits): a control-plane snapshot from any other source rules the
    /// cache out (fencing row 2a).
    cached_source: Option<String>,
    /// Set once another source arrived; never reset. The cache is then no
    /// longer servable for the rest of the process (C3 spec §10.3 row 2a),
    /// whatever state the fallback was in.
    ruled_out: bool,
}

impl Client {
    /// Streams until shutdown. `resume` is the delay after a panic: the
    /// restarted client waits it out (like any reconnect) before its first
    /// attempt. The fencing state and a pending apply survive the restart.
    async fn run(
        &mut self,
        commands: &mut mpsc::UnboundedReceiver<Command>,
        resume: Option<Duration>,
    ) {
        let mut first = match resume {
            None => {
                let identity = &self.config.identity;
                self.status.set_identity(
                    &identity.serial,
                    identity.not_after_ms,
                    identity.loaded_at_ms,
                );
                true
            }
            Some(delay) => {
                if !self.wait(delay, commands).await {
                    return;
                }
                false
            }
        };
        loop {
            if !first {
                self.status.reconnects.fetch_add(1, Ordering::Relaxed);
                self.reload_identity();
            }
            first = false;
            let (end, open_for) = self.stream(commands).await;
            let (reason, level) = match end {
                End::Shutdown => return,
                End::Reconnect | End::Retry => {
                    if matches!(end, End::Retry) {
                        self.retry_cache();
                    }
                    self.backoff.reset();
                    self.status.disconnected("reconnect requested", now_ms());
                    continue;
                }
                End::Failed(reason, level) | End::Closed(reason, level) => (reason, level),
            };
            let delay = self.backoff.after_stream(open_for);
            self.status
                .disconnected(&reason, now_ms() + delay.as_millis() as u64);
            (self.events)(
                level,
                "managed_disconnected",
                json!({ "reason": reason, "retry_in_ms": delay.as_millis() as u64 }),
            );
            if !self.wait(delay, commands).await {
                return;
            }
        }
    }

    /// After a panic unwound out of `run`: the crash ends the stream like
    /// any failure, so the backoff grows across consecutive crashes and
    /// resets only when the crashed stream had been stable. The node shows
    /// disconnected, `CLIENT_FAILED`, with the next attempt's time; one
    /// `managed_client_failed` line at `error`. Returns the delay.
    fn crashed(&mut self) -> Duration {
        let open_for = self.opened.take().map_or(Duration::ZERO, |at| at.elapsed());
        let delay = self.backoff.after_stream(open_for);
        let retry_in_ms = delay.as_millis() as u64;
        self.status
            .disconnected(CLIENT_FAILED, now_ms() + retry_in_ms);
        // The panic's location is in the hook's own line, written as it
        // happened. The sink is the gateway's; a panic in it must not end
        // the thread.
        let fields = json!({ "reason": "panic", "retry_in_ms": retry_in_ms });
        let _ = catch_unwind(AssertUnwindSafe(|| {
            (self.events)(EventLevel::Error, "managed_client_failed", fields)
        }));
        delay
    }

    /// No runtime for the client: it cannot run at all. Disconnected for
    /// good (no next attempt), one `managed_client_failed` line.
    fn stopped(&self) {
        self.status.failed(CLIENT_FAILED);
        let _ = catch_unwind(AssertUnwindSafe(|| {
            (self.events)(
                EventLevel::Error,
                "managed_client_failed",
                json!({ "reason": "runtime" }),
            )
        }));
    }

    /// Sleeps `delay` before the next attempt. An apply that ends meanwhile
    /// is still recorded. False on shutdown.
    async fn wait(
        &mut self,
        delay: Duration,
        commands: &mut mpsc::UnboundedReceiver<Command>,
    ) -> bool {
        let sleep = tokio::time::sleep(delay);
        tokio::pin!(sleep);
        loop {
            let busy = self.pending.is_some();
            tokio::select! {
                _ = &mut sleep => return true,
                outcome = next_outcome(&mut self.pending) => {
                    let pending = self.pending.take().expect("an apply was pending");
                    let _ = self.finish(&pending.attempt, &outcome, None);
                }
                _ = fallback_due(&self.fallback, busy) => self.use_cache(),
                command = commands.recv() => match command {
                    Some(Command::Reconnect) => {
                        self.backoff.reset();
                        self.retry_cache();
                        return true;
                    }
                    Some(Command::Shutdown) | None => return false,
                },
            }
        }
    }

    /// Re-reads the certificate and key (one consistent pair, every startup
    /// check, same node id); a failure keeps the old pair.
    fn reload_identity(&mut self) {
        let b = &self.config.bootstrap;
        match identity::reload(
            &self.config.identity,
            &b.certificate_file,
            &b.private_key_file,
        ) {
            Ok(next) => {
                self.status
                    .set_identity(&next.serial, next.not_after_ms, next.loaded_at_ms);
                self.config.identity = next;
            }
            Err(error) => {
                let p = error.problem();
                (self.events)(
                    EventLevel::Warn,
                    "identity_reload_failed",
                    json!({ "code": p.code, "pointer": p.pointer }),
                );
            }
        }
    }

    /// Re-reads the CA bundle; a failure keeps the old one.
    fn load_trust(&mut self) {
        match identity::load_trust(&self.config.bootstrap.ca_file) {
            Ok(trust) => self.trust = trust,
            Err(error) => {
                let p = error.problem();
                (self.events)(
                    EventLevel::Warn,
                    "identity_reload_failed",
                    json!({ "code": p.code, "pointer": p.pointer }),
                );
            }
        }
    }

    /// One connection attempt and, once open, the stream until it ends,
    /// with how long it was open: from the answer to Hello on, so connect
    /// and Hello time never count towards a stable stream (zero when it
    /// never opened). Commands are honoured during the connect phase too.
    async fn stream(&mut self, commands: &mut mpsc::UnboundedReceiver<Command>) -> (End, Duration) {
        self.load_trust();
        if !self.config.identity.valid_at(now_ms() as i64) {
            (self.events)(
                EventLevel::Warn,
                "identity_expired",
                json!({ "serial": self.config.identity.serial }),
            );
        }
        let dial = match self.dial() {
            Ok(dial) => dial,
            Err(end) => return (end, Duration::ZERO),
        };
        let opening = open(dial);
        tokio::pin!(opening);
        // The cache may come due, and its apply end, while connecting.
        let open = loop {
            let busy = self.pending.is_some();
            tokio::select! {
                open = &mut opening => break open,
                command = commands.recv() => return (command_end(command), Duration::ZERO),
                outcome = next_outcome(&mut self.pending) => {
                    let pending = self.pending.take().expect("an apply was pending");
                    if let Err(end) = self.finish(&pending.attempt, &outcome, None) {
                        return (end, Duration::ZERO);
                    }
                }
                _ = fallback_due(&self.fallback, busy) => self.use_cache(),
            }
        };
        let open = match open {
            Ok(open) => open,
            Err(end) => return (end, Duration::ZERO),
        };
        self.opened = Some(Instant::now());
        self.stream_id += 1;
        self.status.connected_at(now_ms());
        (self.events)(
            EventLevel::Info,
            "managed_connected",
            json!({ "node_id": self.config.identity.node_id }),
        );
        let end = match self.session(open, commands).await {
            Ok(never) => match never {},
            Err(end) => end,
        };
        let open_for = self.opened.take().map_or(Duration::ZERO, |at| at.elapsed());
        (end, open_for)
    }

    /// TLS from the current identity and trust, the endpoint and Hello:
    /// everything `open` needs, owned, so the client stays free while it
    /// connects.
    fn dial(&self) -> Result<Dial, End> {
        let tls = ssl_connector(
            &self.config.identity.chain,
            &self.config.identity.key,
            &self.trust,
        )
        .map_err(|error| End::Failed(format!("TLS_SETUP {error}"), EventLevel::Error))?;
        let connector = OpenSslConnector::new(tls, &self.config.bootstrap.server_name);
        let endpoint = Endpoint::from_shared(self.config.bootstrap.endpoint.clone())
            .map_err(|_| End::Failed("ENDPOINT_INVALID".into(), EventLevel::Error))?;
        Ok(Dial {
            connector,
            endpoint,
            hello: self.fencing.hello(),
            idle: self.timing.idle,
        })
    }

    /// Applies the servable cache through the first-snapshot path, on the
    /// apply thread like any snapshot (C3 spec §10.4 step 3). No ACK.
    fn use_cache(&mut self) {
        let Fallback::Waiting {
            snapshot, early, ..
        } = std::mem::replace(&mut self.fallback, Fallback::None)
        else {
            return;
        };
        if !early {
            (self.events)(
                EventLevel::Info,
                "startup_wait_expired",
                json!({ "generation": snapshot.revision.generation }),
            );
        }
        // Up to 120 s after the load, or later when a control-plane apply
        // held the fallback: the limit may have passed meanwhile (§10.6).
        if !self.still_fresh(&snapshot) {
            return;
        }
        let (reply_tx, reply_rx) = oneshot::channel();
        let attempt = Attempt::of(&snapshot, Origin::Cache);
        if self
            .jobs
            .send((snapshot.clone(), Origin::Cache, reply_tx))
            .is_err()
        {
            self.fallback = Fallback::Failed(snapshot);
            return;
        }
        self.fallback = Fallback::Applying(snapshot);
        // Stream 0 never exists: no result goes to the control plane.
        self.pending = Some(Pending {
            attempt,
            outcome: reply_rx,
            stream_id: 0,
        });
    }

    /// SIGHUP while nothing serves: a failed cache apply is tried again,
    /// if the cache is still fresh and no other source ruled it out (C3
    /// spec §10.4 step 4, §10.3 row 2a).
    fn retry_cache(&mut self) {
        if self.fencing.is_serving() || self.ruled_out {
            return;
        }
        let Fallback::Failed(snapshot) = std::mem::replace(&mut self.fallback, Fallback::None)
        else {
            return;
        };
        if !self.still_fresh(&snapshot) {
            return;
        }
        self.fallback = Fallback::Waiting {
            snapshot,
            deadline: Instant::now(),
            held: false,
            early: true,
        };
    }

    /// The servable cache's staleness check, run again right before it is
    /// applied. A stale cache is not servable: it is dropped and logged
    /// `cache_rejected{stale}`; the fencing state is kept (C3 spec §10.6).
    fn still_fresh(&self, snapshot: &VerifiedSnapshot) -> bool {
        if self.config.staleness.fresh_for(snapshot.max_stale_seconds) {
            return true;
        }
        (self.events)(
            EventLevel::Warn,
            "cache_rejected",
            json!({ "file": cache::SNAPSHOT_FILE, "reason": "stale" }),
        );
        self.status.cache_turned_stale(now_ms() as i64);
        false
    }

    /// A control-plane snapshot that passed the envelope arrived: one from
    /// the cache's own source holds the fallback while it applies; one from
    /// another source rules the cache out for good (fencing row 2a).
    /// Snapshots are queued while any apply is pending, so this sees only
    /// `Waiting`, `Failed` or `None`: a snapshot queued behind a cached
    /// apply is handled after `finish_cached` (or dropped by the reconnect
    /// when the cache applied, and then fenced as row 2b). The `Applying`
    /// guard is belt-and-braces for that invariant.
    fn arrived(&mut self, source: &str) {
        let Some(cached) = self.cached_source.as_deref() else {
            return;
        };
        if cached != source {
            self.ruled_out = true;
            if !matches!(self.fallback, Fallback::Applying(_)) {
                self.fallback = Fallback::None;
            }
        } else if let Fallback::Waiting { held, .. } = &mut self.fallback {
            *held = true;
        }
    }

    /// A NACK of an arrived control-plane snapshot from the cache's source:
    /// temporary codes keep waiting until the deadline, any other code
    /// serves the cache now (C3 spec §10.4 step 3b). A NACK without any
    /// code (an empty list, or every error trimmed to fit the encode cap) is not temporary.
    fn refused(&mut self, codes: &[&str]) {
        if !codes.is_empty() && codes.iter().all(|c| TEMPORARY.contains(c)) {
            if let Fallback::Waiting { held, .. } = &mut self.fallback {
                *held = false;
            }
        } else {
            self.fallback.now();
        }
    }

    /// The open stream: snapshots in, results and heartbeats out. Ends only
    /// with `Err`.
    async fn session(
        &mut self,
        open: Open,
        commands: &mut mpsc::UnboundedReceiver<Command>,
    ) -> Result<Infallible, End> {
        let Open {
            _rpc,
            mut inbound,
            tx,
        } = open;
        let stream_id = self.stream_id;
        let idle_for = self.timing.idle;
        let mut idle = tokio::time::Instant::now() + idle_for;
        let mut beat = tokio::time::interval_at(
            tokio::time::Instant::now() + self.timing.heartbeat,
            self.timing.heartbeat,
        );
        beat.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        let mut heartbeat = 0u64;
        // A snapshot that arrived during an apply (the distributor never
        // sends one); only the newest is kept.
        let mut queued: Option<proto::Snapshot> = None;
        loop {
            let busy = self.pending.is_some();
            tokio::select! {
                message = inbound.message() => {
                    idle = tokio::time::Instant::now() + idle_for;
                    if matches!(message, Ok(Some(_))) {
                        // C3 §10.6: any message on an answered stream is contact.
                        self.config.staleness.contact();
                    }
                    match message {
                        Ok(Some(proto::ControlMessage { payload: Some(control_message::Payload::Snapshot(snapshot)) })) => {
                            if self.pending.is_some() {
                                queued = Some(snapshot);
                            } else {
                                self.handle(snapshot, &tx, stream_id)?;
                            }
                        }
                        // The credential lane: sets and deltas are applied and
                        // answered at once, and never wait for an apply of a
                        // configuration snapshot.
                        Ok(Some(proto::ControlMessage { payload: Some(control_message::Payload::CredentialSet(set)) })) => {
                            let reply = self.credential_lane().on_set(&set, std::time::Instant::now());
                            send(&tx, credential_message(reply))?;
                        }
                        Ok(Some(proto::ControlMessage { payload: Some(control_message::Payload::CredentialDelta(delta)) })) => {
                            let reply = self.credential_lane().on_delta(&delta, std::time::Instant::now());
                            send(&tx, credential_message(reply))?;
                        }
                        Ok(Some(proto::ControlMessage { payload: Some(control_message::Payload::CredentialStatus(status)) })) => {
                            self.credential_lane().on_status(&status, std::time::Instant::now());
                        }
                        Ok(Some(_)) => {}
                        Ok(None) => return Err(End::Closed("stream ended".into(), EventLevel::Warn)),
                        Err(status) => return Err(End::Closed(describe(&status), level_of(&status))),
                    }
                }
                outcome = next_outcome(&mut self.pending) => {
                    let pending = self.pending.take().expect("an apply was pending");
                    // A result goes back only on the stream that sent the snapshot.
                    let reply_on = (pending.stream_id == stream_id).then_some(&tx);
                    self.finish(&pending.attempt, &outcome, reply_on)?;
                    if let Some(snapshot) = queued.take() {
                        self.handle(snapshot, &tx, stream_id)?;
                    }
                }
                _ = fallback_due(&self.fallback, busy) => self.use_cache(),
                _ = beat.tick() => {
                    heartbeat += 1;
                    send(&tx, proto::NodeMessage {
                        payload: Some(node_message::Payload::Heartbeat(proto::Heartbeat { sequence: heartbeat })),
                    })?;
                }
                _ = tokio::time::sleep_until(idle) => {
                    return Err(End::Closed("UNAVAILABLE heartbeat_timeout".into(), EventLevel::Warn));
                }
                command = commands.recv() => return Err(command_end(command)),
            }
        }
    }

    /// The credential channel of this node (`credentials.rs`).
    fn credential_lane(&self) -> crate::credentials::Lane<'_> {
        crate::credentials::Lane {
            node_id: &self.config.identity.node_id,
            registry: gateway_policy::registry::credential_registry(),
            cache: self.config.cache.as_ref(),
            events: &self.events,
        }
    }

    /// Answers at once, or hands the snapshot to the apply thread.
    fn handle(
        &mut self,
        snapshot: proto::Snapshot,
        tx: &mpsc::Sender<proto::NodeMessage>,
        stream_id: u64,
    ) -> Result<(), End> {
        let source = snapshot
            .revision
            .as_ref()
            .map(|r| r.source_id.clone())
            .unwrap_or_default();
        match self.fencing.on_snapshot(snapshot, &self.events) {
            Step::Reply(reply) => {
                let codes: Vec<&str> = reply.errors.iter().map(|e| e.code.as_str()).collect();
                let reached_fencing = !codes.iter().any(|c| ENVELOPE_CODES.contains(c));
                if reply.status == ApplyStatus::Nack as i32 && reached_fencing {
                    self.arrived(&source);
                    self.refused(&codes);
                } else if reply.status == ApplyStatus::Ack as i32 {
                    // A duplicate: the control plane confirms what serves.
                    self.status.confirm_active();
                }
                self.report(&reply);
                send(tx, apply_message(reply))
            }
            Step::Apply(verified) => {
                self.arrived(&source);
                let (reply_tx, reply_rx) = oneshot::channel();
                let attempt = Attempt::of(&verified, Origin::ControlPlane);
                if self
                    .jobs
                    .send((verified, Origin::ControlPlane, reply_tx))
                    .is_err()
                {
                    let failure = vec![ApplyFailure::new(
                        "INTERNAL",
                        "",
                        "the apply thread stopped",
                    )];
                    return self.finish(&attempt, &ApplyOutcome::Rejected(failure), Some(tx));
                }
                self.pending = Some(Pending {
                    attempt,
                    outcome: reply_rx,
                    stream_id,
                });
                Ok(())
            }
        }
    }

    /// Records an outcome and, when `tx` is given, answers on that stream.
    /// The fencing state is updated first, in one assignment, and everything
    /// after it may panic: a crash mid-finish leaves the true active revision,
    /// which the restarted client's Hello reports (spec §10).
    fn finish(
        &mut self,
        attempt: &Attempt,
        outcome: &ApplyOutcome,
        tx: Option<&mpsc::Sender<proto::NodeMessage>>,
    ) -> Result<(), End> {
        if attempt.origin == Origin::Cache {
            return self.finish_cached(attempt, outcome);
        }
        let reply = self.fencing.on_outcome(&attempt.revision, outcome);
        match outcome {
            ApplyOutcome::Applied => {
                self.fallback = Fallback::None;
                self.config.staleness.set_limit(attempt.max_stale_seconds);
                self.status.set_active_with_secrets(
                    &attempt.deployment_set_id,
                    &attempt.revision,
                    attempt.secret_pins.clone(),
                );
            }
            ApplyOutcome::Rejected(errors) => {
                let codes: Vec<&str> = errors.iter().map(|e| e.code.as_str()).collect();
                self.refused(&codes);
            }
        }
        self.report(&reply);
        match tx {
            Some(tx) => send(tx, apply_message(reply)),
            None => Ok(()),
        }
    }

    /// The cache's own outcome: no ApplyResult. Applied: the node serves
    /// it as `active_from_cache` and reconnects at once, so the next Hello
    /// reports it (C3 spec §10.4 step 3). Failed: logged, kept for SIGHUP.
    fn finish_cached(&mut self, attempt: &Attempt, outcome: &ApplyOutcome) -> Result<(), End> {
        let Fallback::Applying(snapshot) = std::mem::replace(&mut self.fallback, Fallback::None)
        else {
            return Ok(());
        };
        match outcome {
            ApplyOutcome::Applied => {
                let _ = self.fencing.on_outcome(&attempt.revision, outcome);
                self.config.staleness.set_limit(attempt.max_stale_seconds);
                self.status
                    .set_active_from_cache(&attempt.deployment_set_id, &attempt.revision);
                (self.events)(
                    EventLevel::Info,
                    "cache_applied",
                    json!({ "generation": attempt.revision.generation }),
                );
                Err(End::Reconnect)
            }
            ApplyOutcome::Rejected(errors) => {
                let codes: Vec<&str> = errors.iter().map(|e| e.code.as_str()).collect();
                self.status.cache_apply_failed(now_ms() as i64);
                (self.events)(
                    EventLevel::Error,
                    "cache_apply_failed",
                    json!({ "error_codes": codes }),
                );
                // Kept for SIGHUP. `ruled_out` cannot be set yet (see
                // `arrived`); the guard is belt-and-braces.
                if !self.ruled_out {
                    self.fallback = Fallback::Failed(snapshot);
                }
                Ok(())
            }
        }
    }

    /// Status, counters and one `managed_apply` line for every ApplyResult.
    fn report(&self, reply: &proto::ApplyResult) {
        let ack = reply.status == ApplyStatus::Ack as i32;
        let errors: Vec<ApplyFailure> = reply
            .errors
            .iter()
            .map(|e| ApplyFailure::new(&e.code, e.pointer.clone(), e.message.clone()))
            .collect();
        self.status
            .record_apply(now_ms(), &reply.attempted_snapshot_id, ack, &errors);
        let codes: Vec<&str> = reply.errors.iter().map(|e| e.code.as_str()).collect();
        (self.events)(
            if ack {
                EventLevel::Info
            } else {
                EventLevel::Warn
            },
            "managed_apply",
            json!({ "snapshot_id": reply.attempted_snapshot_id, "status": if ack { "ack" } else { "nack" }, "error_codes": codes }),
        );
    }
}

/// What `open` needs, taken from the client before the connect starts.
struct Dial {
    connector: OpenSslConnector,
    endpoint: Endpoint,
    hello: proto::NodeMessage,
    idle: Duration,
}

/// The channel, then `Connect` with Hello queued as the first message.
async fn open(dial: Dial) -> Result<Open, End> {
    let Dial {
        connector,
        endpoint,
        hello,
        idle,
    } = dial;
    let channel =
        match tokio::time::timeout(CHANNEL_TIMEOUT, endpoint.connect_with_connector(connector))
            .await
        {
            Ok(Ok(channel)) => channel,
            Ok(Err(error)) => {
                return Err(End::Failed(
                    format!("CONNECT_FAILED {}", error_kind(&error)),
                    EventLevel::Warn,
                ));
            }
            Err(_) => {
                return Err(End::Failed(
                    "CONNECT_FAILED timeout".into(),
                    EventLevel::Warn,
                ));
            }
        };
    let mut rpc = ConfigurationServiceClient::new(channel)
        .max_decoding_message_size(DECODE_CAP)
        .max_encoding_message_size(ENCODE_CAP);
    let (tx, rx) = mpsc::channel::<proto::NodeMessage>(OUTBOUND);
    let _ = tx.try_send(hello);
    let inbound = match tokio::time::timeout(idle, rpc.connect(ReceiverStream::new(rx))).await {
        Ok(Ok(response)) => response.into_inner(),
        Ok(Err(status)) => return Err(End::Failed(describe(&status), level_of(&status))),
        Err(_) => {
            return Err(End::Failed(
                "UNAVAILABLE no answer to Hello".into(),
                EventLevel::Warn,
            ));
        }
    };
    Ok(Open {
        _rpc: rpc,
        inbound,
        tx,
    })
}

/// Queues `message` without waiting; a full or closed queue ends the stream.
fn send(tx: &mpsc::Sender<proto::NodeMessage>, message: proto::NodeMessage) -> Result<(), End> {
    tx.try_send(message).map_err(|error| match error {
        mpsc::error::TrySendError::Full(_) => End::Closed(
            "UNAVAILABLE the control plane stopped reading".into(),
            EventLevel::Warn,
        ),
        mpsc::error::TrySendError::Closed(_) => {
            End::Closed("stream ended".into(), EventLevel::Warn)
        }
    })
}

fn apply_message(reply: proto::ApplyResult) -> proto::NodeMessage {
    proto::NodeMessage {
        payload: Some(node_message::Payload::ApplyResult(reply)),
    }
}

fn credential_message(reply: proto::CredentialApplyResult) -> proto::NodeMessage {
    proto::NodeMessage {
        payload: Some(node_message::Payload::CredentialResult(reply)),
    }
}

/// `CODE details`, e.g. `PERMISSION_DENIED node_not_registered`.
fn describe(status: &tonic::Status) -> String {
    let details: String = status.message().chars().take(64).collect();
    format!("{} {details}", code_name(status.code()))
        .trim_end()
        .to_string()
}

/// Refusals the operator must act on are errors (spec §10).
fn level_of(status: &tonic::Status) -> EventLevel {
    match status.code() {
        tonic::Code::PermissionDenied | tonic::Code::Unauthenticated => EventLevel::Error,
        _ => EventLevel::Warn,
    }
}

/// A transport error's kind without addresses or certificate details. A
/// refused control-plane certificate names OpenSSL's reason (for example
/// `hostname mismatch`), which holds neither.
fn error_kind(error: &tonic::transport::Error) -> String {
    use std::error::Error;
    let mut source = error.source();
    while let Some(inner) = source {
        if let Some(io) = inner.downcast_ref::<std::io::Error>() {
            // `HandshakeError` travels inside the connector's `io::Error`.
            let handshake = io
                .get_ref()
                .and_then(|e| e.downcast_ref::<HandshakeError>());
            if let Some(handshake) = handshake {
                return match handshake.verify_result() {
                    Some(verify) => format!("tls_certificate_refused {}", verify.error_string()),
                    None => "tls_handshake".into(),
                };
            }
            return match io.kind() {
                std::io::ErrorKind::ConnectionRefused => "connection_refused",
                std::io::ErrorKind::TimedOut => "timeout",
                _ => "tls_or_io",
            }
            .into();
        }
        source = inner.source();
    }
    "transport".into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::envelope::tests::{SET, material, snapshot, with_secrets};

    type Seen = Arc<std::sync::Mutex<Vec<(EventLevel, String, Value)>>>;

    fn events() -> (Events, Seen) {
        let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
        let sink = Arc::clone(&seen);
        let events: Events = Arc::new(move |level, name, fields| {
            sink.lock().unwrap().push((level, name.to_string(), fields))
        });
        (events, seen)
    }

    fn fencing() -> Fencing {
        Fencing::new("edge-1", vec!["routing".into(), "managed".into()], "0.2.0")
    }

    fn reply(step: Step) -> proto::ApplyResult {
        match step {
            Step::Reply(reply) => reply,
            Step::Apply(_) => panic!("expected a reply"),
        }
    }

    fn verified(step: Step) -> VerifiedSnapshot {
        match step {
            Step::Apply(v) => v,
            Step::Reply(r) => panic!("expected an apply, got {r:?}"),
        }
    }

    #[test]
    fn a_first_snapshot_is_applied_and_becomes_active_only_on_success() {
        let (events, _) = events();
        let mut fencing = fencing();
        let v = verified(fencing.on_snapshot(snapshot(1, 3, b"{}"), &events));
        let nack = fencing.on_outcome(
            &v.revision,
            &ApplyOutcome::Rejected(vec![ApplyFailure::new("INVALID_VALUE", "/spec", "bad")]),
        );
        assert_eq!(
            (nack.status, nack.active_revision.is_none()),
            (ApplyStatus::Nack as i32, true)
        );
        assert_eq!(nack.errors[0].code, "INVALID_VALUE");
        assert!(fencing.active().is_none());
        let ack = fencing.on_outcome(&v.revision, &ApplyOutcome::Applied);
        assert_eq!(ack.status, ApplyStatus::Ack as i32);
        assert_eq!(ack.active_revision.unwrap().generation, 3);
        assert_eq!(ack.attempted_snapshot_id, format!("{SET}/1/3"));
    }

    #[test]
    fn an_attempt_keeps_the_ids_and_versions_of_the_bundle_and_no_values() {
        let (events, _) = events();
        let fencing = fencing();
        let mut v = verified(fencing.on_snapshot(snapshot(1, 3, b"{}"), &events));
        v.secrets = Arc::new(
            gateway_config::SecretBundle::from_entries(vec![
                gateway_config::SecretEntry {
                    id: "edge-key".into(),
                    version: "2".into(),
                    media_type: "application/x-pem-file".into(),
                    sha256: [0; 32],
                    value: gateway_config::Secret::new(b"fake".to_vec()),
                },
                gateway_config::SecretEntry {
                    id: "edge-cert".into(),
                    version: "5".into(),
                    media_type: "application/x-pem-file".into(),
                    sha256: [1; 32],
                    value: gateway_config::Secret::new(b"fake".to_vec()),
                },
            ])
            .unwrap(),
        );
        let attempt = Attempt::of(&v, Origin::ControlPlane);
        assert_eq!(
            attempt.secret_pins,
            [
                ("edge-cert".to_string(), "5".to_string()),
                ("edge-key".to_string(), "2".to_string())
            ]
        );
    }

    #[test]
    fn duplicates_are_acked_without_an_apply_and_conflicts_raise_an_event() {
        let (events, seen) = events();
        let mut fencing = fencing();
        let v = verified(fencing.on_snapshot(snapshot(1, 3, b"{}"), &events));
        fencing.on_outcome(&v.revision, &ApplyOutcome::Applied);
        let duplicate = reply(fencing.on_snapshot(snapshot(1, 3, b"{}"), &events));
        assert_eq!(duplicate.status, ApplyStatus::Ack as i32);
        let conflict = reply(fencing.on_snapshot(snapshot(1, 3, b"{ }"), &events));
        assert_eq!(conflict.errors[0].code, GENERATION_CONFLICT);
        assert_eq!(conflict.active_revision.unwrap().generation, 3);
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert_eq!(
            (seen[0].0, seen[0].1.as_str()),
            (EventLevel::Error, "generation_conflict")
        );
        assert_eq!(seen[0].2["active_sha256"].as_str().unwrap().len(), 64);
        let stale = reply(fencing.on_snapshot(snapshot(1, 2, b"{}"), &events));
        assert_eq!(stale.errors[0].code, fence::GENERATION_STALE);
        assert!(matches!(
            fencing.on_snapshot(snapshot(2, 1, b"[]"), &events),
            Step::Apply(_)
        ));
    }

    #[test]
    fn a_conflict_caused_by_another_bundle_says_so_without_printing_a_value() {
        let (events, seen) = events();
        let mut fencing = fencing();
        let first = with_secrets(
            snapshot(1, 3, b"{}"),
            vec![material("alpha", "1", b"canary-a")],
        );
        let v = verified(fencing.on_snapshot(first, &events));
        fencing.on_outcome(&v.revision, &ApplyOutcome::Applied);
        let other = with_secrets(
            snapshot(1, 3, b"{}"),
            vec![material("alpha", "2", b"canary-b")],
        );
        let conflict = reply(fencing.on_snapshot(other, &events));
        assert_eq!(conflict.errors[0].code, GENERATION_CONFLICT);
        // Another payload under the same bundle is a conflict too, with the flag off.
        let same_bundle = with_secrets(
            snapshot(1, 3, b"{ }"),
            vec![material("alpha", "1", b"canary-a")],
        );
        reply(fencing.on_snapshot(same_bundle, &events));
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 2);
        assert_eq!(seen[0].2["bundle_differs"], true);
        assert_eq!(seen[0].2["active_sha256"], seen[0].2["incoming_sha256"]);
        assert_eq!(seen[1].2["bundle_differs"], false);
        assert!(!format!("{seen:?}").contains("canary"));
    }

    #[test]
    fn envelope_and_capability_failures_are_nacked_with_the_attempted_id() {
        let (events, _) = events();
        let fencing = fencing();
        let mut bad = snapshot(1, 1, b"{}");
        bad.revision.as_mut().unwrap().payload_sha256 = vec![0; 32];
        let nack = reply(fencing.on_snapshot(bad, &events));
        assert_eq!(nack.errors[0].code, envelope::PAYLOAD_DIGEST_MISMATCH);
        assert_eq!(nack.attempted_snapshot_id, format!("{SET}/1/1"));
        let mut needs = snapshot(1, 1, b"{}");
        needs.required_capabilities.push("unknown_cap".into());
        let nack = reply(fencing.on_snapshot(needs, &events));
        assert_eq!(
            (
                nack.errors[0].code.as_str(),
                nack.errors[0].pointer.as_str()
            ),
            (envelope::CAPABILITY_MISSING, "/required_capabilities/2")
        );
    }

    #[test]
    fn the_secret_envelope_codes_never_count_as_reaching_fencing() {
        for code in [
            envelope::SECRETS_UNSUPPORTED,
            envelope::SECRET_INVALID,
            envelope::SECRET_TOO_LARGE,
            envelope::SECRET_DIGEST_MISMATCH,
            envelope::SECRETS_DIGEST_MISMATCH,
        ] {
            assert!(
                ENVELOPE_CODES.contains(&code),
                "{code} must be an envelope code"
            );
        }
        // A fence refusal and an apply refusal are not envelope codes.
        assert!(!ENVELOPE_CODES.contains(&"GENERATION_CONFLICT"));
        assert!(!ENVELOPE_CODES.contains(&"SECRET_MISSING"));
    }

    #[test]
    fn hello_carries_the_active_revision_and_no_set_id() {
        let (events, _) = events();
        let mut fencing = fencing();
        let Some(node_message::Payload::Hello(hello)) = fencing.hello().payload else {
            panic!()
        };
        assert_eq!(
            (hello.node_id.as_str(), hello.deployment_set_id.as_str()),
            ("edge-1", "")
        );
        assert_eq!(hello.supported_payload_formats, [PAYLOAD_FORMAT]);
        assert!(hello.active_revision.is_none());
        let v = verified(fencing.on_snapshot(snapshot(4, 9, b"{}"), &events));
        fencing.on_outcome(&v.revision, &ApplyOutcome::Applied);
        let Some(node_message::Payload::Hello(hello)) = fencing.hello().payload else {
            panic!()
        };
        assert_eq!(hello.active_revision.unwrap().epoch, "4");
    }

    #[test]
    fn a_node_nacks_a_snapshot_of_another_source_kind_and_applies_its_own() {
        let (events, _) = events();
        let kube = fencing().with_source(SourceKind::Kubernetes);
        let nack = reply(kube.on_snapshot(snapshot(1, 1, b"{}"), &events));
        assert_eq!(nack.status, ApplyStatus::Nack as i32);
        assert_eq!(nack.errors[0].code, envelope::SOURCE_KIND_MISMATCH);
        assert_eq!(nack.errors[0].pointer, "/revision/source_id");
        assert!(kube.active().is_none() && kube.floor().is_none());
        let mut own = snapshot(1, 1, b"{}");
        own.revision.as_mut().unwrap().source_id = format!("kubernetes:{}", own.deployment_set_id);
        let v = verified(kube.on_snapshot(own.clone(), &events));
        assert_eq!(v.revision.source_id, own.revision.unwrap().source_id);
        // A control-plane node refuses the same snapshot.
        let cp = fencing();
        let mut refused = snapshot(1, 1, b"{}");
        refused.revision.as_mut().unwrap().source_id =
            format!("kubernetes:{}", refused.deployment_set_id);
        let nack = reply(cp.on_snapshot(refused, &events));
        assert_eq!(nack.errors[0].code, envelope::SOURCE_KIND_MISMATCH);
    }

    fn key_of(epoch: u64, generation: u64, payload: &[u8]) -> RevisionKey {
        verify_ok_at(epoch, generation, payload).revision
    }

    fn verify_ok_at(epoch: u64, generation: u64, payload: &[u8]) -> VerifiedSnapshot {
        envelope::verify(snapshot(epoch, generation, payload), "0.2.0").unwrap()
    }

    #[test]
    fn a_persisted_floor_fences_but_is_not_reported_until_it_serves() {
        let (events, _) = events();
        let floor = key_of(2, 7, b"{}");
        let mut fencing = fencing().with_floor(Some(floor.clone()));
        assert!(fencing.active().is_none());
        let Some(node_message::Payload::Hello(hello)) = fencing.hello().payload else {
            panic!()
        };
        assert!(
            hello.active_revision.is_none(),
            "an unserved floor is not reported"
        );
        // Rows 3, 5, 7 against the floor.
        let stale = reply(fencing.on_snapshot(snapshot(2, 6, b"{}"), &events));
        assert_eq!(stale.errors[0].code, fence::GENERATION_STALE);
        assert!(stale.active_revision.is_none());
        let epoch = reply(fencing.on_snapshot(snapshot(1, 9, b"{}"), &events));
        assert_eq!(epoch.errors[0].code, fence::EPOCH_STALE);
        let conflict = reply(fencing.on_snapshot(snapshot(2, 7, b"[]"), &events));
        assert_eq!(conflict.errors[0].code, GENERATION_CONFLICT);
        // Row 6b: the persisted revision itself is applied, not ACKed.
        let same = verified(fencing.on_snapshot(snapshot(2, 7, b"{}"), &events));
        assert_eq!(same.revision, floor);
        fencing.on_outcome(&same.revision, &ApplyOutcome::Applied);
        assert!(fencing.is_serving());
        // Row 6a once serving.
        let duplicate = reply(fencing.on_snapshot(snapshot(2, 7, b"{}"), &events));
        assert_eq!(duplicate.status, ApplyStatus::Ack as i32);
        assert_eq!(duplicate.active_revision.unwrap().generation, 7);
    }

    #[test]
    fn startup_floor_is_never_below_the_cached_revision() {
        let wait = Duration::from_secs(15);
        let at = |epoch, generation, payload: &[u8]| verify_ok_at(epoch, generation, payload);
        let startup = |floor: Option<RevisionKey>, cached: VerifiedSnapshot| {
            Startup {
                floor,
                cached: Some(cached),
                wait,
            }
            .settled()
        };
        // A cache without a floor: the cache's revision fences.
        let settled = startup(None, at(1, 7, b"{}"));
        assert_eq!(settled.floor, Some(key_of(1, 7, b"{}")));
        assert_eq!(settled.cached.unwrap().revision, key_of(1, 7, b"{}"));
        assert_eq!(settled.wait, wait);
        // The same revision: unchanged.
        let settled = startup(Some(key_of(1, 7, b"{}")), at(1, 7, b"{}"));
        assert_eq!(settled.floor, Some(key_of(1, 7, b"{}")));
        assert!(settled.cached.is_some());
        // A cache above the floor raises it, and is served.
        let settled = startup(Some(key_of(1, 6, b"{}")), at(1, 7, b"{}"));
        assert_eq!(settled.floor, Some(key_of(1, 7, b"{}")));
        assert!(settled.cached.is_some());
        let settled = startup(Some(key_of(1, 9, b"{}")), at(2, 1, b"{}"));
        assert_eq!(settled.floor, Some(key_of(2, 1, b"{}")));
        assert!(settled.cached.is_some());
        // Below the floor, the same generation with other content, or
        // another source: the floor stays and the cache is not served, so
        // serving it can never move the floor down or sideways.
        for (floor, cached) in [
            (key_of(1, 7, b"{}"), at(1, 6, b"{}")),
            (key_of(2, 1, b"{}"), at(1, 9, b"{}")),
            (key_of(1, 7, b"{}"), at(1, 7, b"[]")),
            (
                key_of(1, 7, b"{}"),
                envelope::verify(other_set(9, 9), "0.2.0").unwrap(),
            ),
        ] {
            let settled = startup(Some(floor.clone()), cached);
            assert_eq!(settled.floor, Some(floor));
            assert!(settled.cached.is_none());
        }
        // No cache: the floor alone, as loaded.
        let settled = Startup {
            floor: Some(key_of(1, 7, b"{}")),
            cached: None,
            wait,
        }
        .settled();
        assert_eq!(settled.floor, Some(key_of(1, 7, b"{}")));
    }

    pub(crate) const OTHER_SET: &str = "0b9e8f3a-6c1d-4e2f-8a7b-5c4d3e2f1a0b";

    /// A valid snapshot of another deployment set (a moved node).
    pub(crate) fn other_set(epoch: u64, generation: u64) -> proto::Snapshot {
        let mut other = snapshot(epoch, generation, b"{}");
        other.deployment_set_id = OTHER_SET.into();
        let revision = other.revision.as_mut().unwrap();
        revision.source_id = format!("control-plane:{OTHER_SET}");
        revision.snapshot_id = format!("{OTHER_SET}/{epoch}/{generation}");
        other
    }

    #[test]
    fn another_source_is_accepted_before_serving_and_refused_after() {
        let (events, seen) = events();
        let other = other_set(1, 1);
        let moved = fencing().with_floor(Some(key_of(2, 7, b"{}")));
        assert!(matches!(
            moved.on_snapshot(other.clone(), &events),
            Step::Apply(_)
        ));
        let seen_now = seen.lock().unwrap().clone();
        assert_eq!(seen_now.len(), 1);
        assert_eq!(
            (seen_now[0].0, seen_now[0].1.as_str()),
            (EventLevel::Warn, "source_changed")
        );
        assert_eq!(seen_now[0].2["to"], format!("control-plane:{OTHER_SET}"));
        let mut serving = fencing();
        let v = verified(serving.on_snapshot(snapshot(2, 7, b"{}"), &events));
        serving.on_outcome(&v.revision, &ApplyOutcome::Applied);
        let refused = reply(serving.on_snapshot(other, &events));
        assert_eq!(refused.errors[0].code, fence::SOURCE_CHANGED);
    }

    #[test]
    fn an_apply_result_is_cut_to_fit_the_encode_cap() {
        let long = "x".repeat(300);
        let errors: Vec<ApplyFailure> = (0..envelope::MAX_ERRORS)
            .map(|i| {
                ApplyFailure::new(
                    "INVALID_VALUE",
                    format!("/spec/routes/{i}"),
                    "\u{1F600}".repeat(600),
                )
            })
            .collect();
        let nack = result("edge-1", &long, false, None, &errors);
        assert_eq!(
            nack.attempted_snapshot_id.chars().count(),
            MAX_ATTEMPTED_CHARS
        );
        assert!(prost::Message::encoded_len(&nack) + FRAME_SLACK <= ENCODE_CAP);
        assert!(!nack.errors.is_empty() && nack.errors.len() < envelope::MAX_ERRORS);
        assert_eq!(
            nack.errors[0].pointer, "/spec/routes/0",
            "the first errors are kept"
        );
        let small = result("edge-1", "s/1/1", false, None, &errors[..3]);
        assert_eq!(small.errors.len(), 3);
    }

    #[test]
    fn status_codes_are_named_like_the_spec() {
        let status = tonic::Status::permission_denied("node_not_registered");
        assert_eq!(describe(&status), "PERMISSION_DENIED node_not_registered");
        assert_eq!(level_of(&status), EventLevel::Error);
        assert_eq!(
            level_of(&tonic::Status::unavailable("shutting_down")),
            EventLevel::Warn
        );
    }

    // ---- Beyond the brief: the 4 MiB cap and the apply thread's guard ----

    #[test]
    fn an_oversized_payload_is_nacked_and_never_reaches_the_pipeline() {
        let (events, _) = events();
        let fencing = fencing();
        let big = vec![b' '; MAX_PAYLOAD_BYTES + 1];
        let nack = reply(fencing.on_snapshot(snapshot(1, 1, &big), &events));
        assert_eq!(nack.status, ApplyStatus::Nack as i32);
        assert_eq!(nack.errors[0].code, envelope::PAYLOAD_TOO_LARGE);
        assert_eq!(nack.attempted_snapshot_id, format!("{SET}/1/1"));
        let fits = vec![b' '; MAX_PAYLOAD_BYTES];
        assert!(matches!(
            fencing.on_snapshot(snapshot(1, 1, &fits), &events),
            Step::Apply(_)
        ));
    }

    /// Answers `apply` and `apply_cached` differently, to show which one a snapshot reaches.
    struct Split;

    impl Apply for Split {
        fn apply(&self, _snapshot: &VerifiedSnapshot) -> ApplyOutcome {
            ApplyOutcome::Applied
        }

        fn apply_cached(&self, _snapshot: &VerifiedSnapshot) -> ApplyOutcome {
            ApplyOutcome::Rejected(vec![ApplyFailure::new("FROM_CACHE", "", "cached")])
        }
    }

    #[test]
    fn a_snapshot_from_the_cache_is_applied_through_apply_cached() {
        let v = verify_ok(b"{}");
        assert_eq!(
            run_apply(&Split, &v, Origin::ControlPlane),
            ApplyOutcome::Applied
        );
        let ApplyOutcome::Rejected(errors) = run_apply(&Split, &v, Origin::Cache) else {
            panic!("the cache origin must reach apply_cached");
        };
        assert_eq!(errors[0].code, "FROM_CACHE");
    }

    struct Recorder(std::sync::Mutex<Vec<usize>>);

    impl Apply for Recorder {
        fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
            self.0.lock().unwrap().push(snapshot.payload.len());
            if snapshot.payload == b"panic" {
                panic!("the pipeline panicked");
            }
            ApplyOutcome::Applied
        }
    }

    #[test]
    fn the_apply_thread_caps_the_payload_and_turns_a_panic_into_internal() {
        let recorder = Recorder(std::sync::Mutex::new(Vec::new()));
        let mut v = verify_ok(b"{}");
        assert_eq!(
            run_apply(&recorder, &v, Origin::ControlPlane),
            ApplyOutcome::Applied
        );
        // A VerifiedSnapshot built by hand past `envelope::verify`.
        v.payload = vec![b' '; MAX_PAYLOAD_BYTES + 1];
        let ApplyOutcome::Rejected(errors) = run_apply(&recorder, &v, Origin::ControlPlane) else {
            panic!("an oversized payload must be refused")
        };
        assert_eq!(
            (errors[0].code.as_str(), errors[0].pointer.as_str()),
            (envelope::PAYLOAD_TOO_LARGE, "/runtime_config_json")
        );
        v.payload = b"panic".to_vec();
        let ApplyOutcome::Rejected(errors) = run_apply(&recorder, &v, Origin::ControlPlane) else {
            panic!("a panic must be a NACK")
        };
        assert_eq!(errors[0].code, "INTERNAL");
        assert_eq!(*recorder.0.lock().unwrap(), [2, 5]);
    }

    fn verify_ok(payload: &[u8]) -> VerifiedSnapshot {
        envelope::verify(snapshot(1, 1, payload), "0.2.0").unwrap()
    }

    // ---- Beyond the brief: the stream loop against a fake control plane ----

    use std::path::{Path, PathBuf};
    use std::sync::atomic::AtomicUsize;

    use crate::bootstrap::CacheSettings;
    use crate::identity::testpki::{self, Ca};
    use fake::FakeCp;

    const DAY: i64 = 86_400;
    const WAIT: Duration = Duration::from_secs(10);

    fn fast() -> Timing {
        Timing {
            heartbeat: Duration::from_millis(100),
            idle: Duration::from_millis(700),
            stable: backoff::STABLE_STREAM,
        }
    }

    /// Node identity files issued by `ca` for `node_id` with `serial`.
    fn write_identity(dir: &Path, ca: &Ca, node_id: &str, serial: u32) {
        let key = testpki::key();
        let uri = format!("zaaf://node/{node_id}");
        let leaf = testpki::leaf(ca, &[uri.as_str()], serial, (0, 1), &key);
        testpki::write(dir, &leaf, &[], &key, 0o600);
    }

    fn bootstrap(dir: &Path, port: u16) -> Bootstrap {
        Bootstrap {
            path: dir.join("bootstrap.json"),
            endpoint: format!("https://127.0.0.1:{port}"),
            host: "127.0.0.1".into(),
            port,
            server_name: "cp.test".into(),
            certificate_file: dir.join("node.crt"),
            private_key_file: dir.join("node.key"),
            ca_file: dir.join("ca.pem"),
            admin_socket: dir.join("admin.sock"),
            metrics_address: "127.0.0.1:0".parse().unwrap(),
            cache: CacheSettings {
                enabled: false,
                directory: dir.join("cache"),
                startup_wait: Duration::ZERO,
            },
            allowed_roots: vec![],
            health_address: None,
            source: SourceKind::default(),
        }
    }

    /// A gated pipeline: each apply reports its snapshot id and blocks
    /// until the test releases an outcome.
    struct Gate {
        called: mpsc::UnboundedSender<String>,
        outcomes: std::sync::Mutex<std::sync::mpsc::Receiver<ApplyOutcome>>,
        running: AtomicUsize,
        most: AtomicUsize,
    }

    impl Apply for Gate {
        fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
            let now = self.running.fetch_add(1, Ordering::SeqCst) + 1;
            self.most.fetch_max(now, Ordering::SeqCst);
            let _ = self.called.send(snapshot.revision.snapshot_id.clone());
            let outcome = self
                .outcomes
                .lock()
                .unwrap()
                .recv()
                .unwrap_or(ApplyOutcome::Applied);
            self.running.fetch_sub(1, Ordering::SeqCst);
            outcome
        }
    }

    struct Node {
        dir: PathBuf,
        ca: Ca,
        handle: ClientHandle,
        status: Arc<ManagedStatus>,
        seen: Seen,
        gate: Arc<Gate>,
        called: mpsc::UnboundedReceiver<String>,
        release: std::sync::mpsc::Sender<ApplyOutcome>,
        staleness: Arc<Staleness>,
    }

    impl Node {
        async fn called(&mut self) -> String {
            tokio::time::timeout(WAIT, self.called.recv())
                .await
                .expect("an apply in time")
                .expect("the gate is alive")
        }

        fn rotate(&self, node_id: &str, serial: u32) {
            write_identity(&self.dir, &self.ca, node_id, serial);
        }

        /// Waits for an event named `name` whose fields satisfy `test`.
        async fn event(&self, name: &str, test: impl Fn(&Value) -> bool) -> (EventLevel, Value) {
            let deadline = Instant::now() + WAIT;
            loop {
                let found = self
                    .seen
                    .lock()
                    .unwrap()
                    .iter()
                    .find(|(_, n, f)| n == name && test(f))
                    .map(|(l, _, f)| (*l, f.clone()));
                if let Some(found) = found {
                    return found;
                }
                assert!(Instant::now() < deadline, "no {name} event");
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        }
    }

    /// A node with identity `edge-1` (serial 2) talking to `cp`.
    fn start(label: &str, cp: &FakeCp, ca: Ca) -> Node {
        start_with(label, cp, ca, None, fast())
    }

    /// Decides, per event name, whether the test sink panics.
    type Panics = Arc<dyn Fn(&str) -> bool + Send + Sync>;

    /// Panics on the first `times` events named `name`.
    fn panic_on(name: &'static str, times: usize) -> Panics {
        let left = std::sync::Mutex::new(times);
        Arc::new(move |event| {
            let mut left = left.lock().unwrap_or_else(|e| e.into_inner());
            let hit = event == name && *left > 0;
            if hit {
                *left -= 1;
            }
            hit
        })
    }

    /// `start`, with an `Events` sink that panics (on the client thread)
    /// right after recording an event that `panics` picks.
    fn start_with(
        label: &str,
        cp: &FakeCp,
        ca: Ca,
        panics: Option<Panics>,
        timing: Timing,
    ) -> Node {
        start_full(label, cp, ca, panics, timing, |_| {
            (None, Startup::default())
        })
    }

    /// A cache in `<dir>/cache` for `edge-1`.
    fn cache_in(dir: &Path) -> Arc<Cache> {
        let (events, _) = events();
        Arc::new(
            Cache::open(
                &dir.join("cache"),
                "edge-1",
                "0.2.0",
                vec!["routing".into(), "managed".into()],
                crate::clock::SystemClock::shared(),
                events,
            )
            .unwrap(),
        )
    }

    /// The servable cache holds generation 7 (`snap(7)`'s payload).
    fn cached_seven(wait: Duration) -> Startup {
        let cached = verify_ok_at(1, 7, br#"{"generation":7}"#);
        Startup {
            floor: Some(cached.revision.clone()),
            cached: Some(cached),
            wait,
        }
    }

    fn start_full(
        label: &str,
        cp: &FakeCp,
        ca: Ca,
        panics: Option<Panics>,
        timing: Timing,
        setup: impl FnOnce(&Path) -> (Option<Arc<Cache>>, Startup),
    ) -> Node {
        let clock = crate::clock::SystemClock::shared();
        start_on(label, cp, ca, panics, timing, clock, |dir, _| setup(dir))
    }

    /// `start_full` with the staleness tracker on `clock`; `setup` may
    /// restore its anchor before the client starts.
    fn start_on(
        label: &str,
        cp: &FakeCp,
        ca: Ca,
        panics: Option<Panics>,
        timing: Timing,
        clock: Arc<dyn crate::clock::Clock>,
        setup: impl FnOnce(&Path, &Staleness) -> (Option<Arc<Cache>>, Startup),
    ) -> Node {
        start_from(
            label,
            cp,
            ca,
            panics,
            timing,
            clock,
            SourceKind::default(),
            setup,
        )
    }

    /// `start_on` for a node whose bootstrap names `source`.
    #[allow(clippy::too_many_arguments)]
    fn start_from(
        label: &str,
        cp: &FakeCp,
        ca: Ca,
        panics: Option<Panics>,
        timing: Timing,
        clock: Arc<dyn crate::clock::Clock>,
        source: SourceKind,
        setup: impl FnOnce(&Path, &Staleness) -> (Option<Arc<Cache>>, Startup),
    ) -> Node {
        let dir = testpki::dir(label);
        write_identity(&dir, &ca, "edge-1", 2);
        std::fs::write(dir.join("ca.pem"), ca.cert.to_pem().unwrap()).unwrap();
        let bootstrap = Bootstrap {
            source,
            ..bootstrap(&dir, cp.port)
        };
        let identity =
            identity::load(&bootstrap.certificate_file, &bootstrap.private_key_file).unwrap();
        let status = Arc::new(ManagedStatus::new("edge-1", &bootstrap.endpoint));
        let (recorded, seen) = events();
        let events: Events = Arc::new(move |level, name, fields| {
            recorded(level, name, fields);
            if panics.as_ref().is_some_and(|p| p(name)) {
                panic!("the events sink panicked");
            }
        });
        let (called_tx, called) = mpsc::unbounded_channel();
        let (release, outcomes) = std::sync::mpsc::channel();
        let gate = Arc::new(Gate {
            called: called_tx,
            outcomes: std::sync::Mutex::new(outcomes),
            running: AtomicUsize::new(0),
            most: AtomicUsize::new(0),
        });
        let staleness = Arc::new(Staleness::new(clock, Box::new(|_| {})));
        let (cache, startup) = setup(&dir, &staleness);
        let config = ClientConfig {
            bootstrap,
            identity,
            runtime_version: "0.2.0".into(),
            capabilities: vec!["routing".into(), "managed".into()],
            staleness: Arc::clone(&staleness),
            cache,
            startup,
        };
        let handle = spawn_with(
            config,
            Arc::clone(&gate) as Arc<dyn Apply>,
            events,
            Arc::clone(&status),
            timing,
        )
        .unwrap();
        Node {
            dir,
            ca,
            handle,
            status,
            seen,
            gate,
            called,
            release,
            staleness,
        }
    }

    fn snap(generation: u64) -> proto::ControlMessage {
        let payload = format!("{{\"generation\":{generation}}}");
        proto::ControlMessage {
            payload: Some(control_message::Payload::Snapshot(snapshot(
                1,
                generation,
                payload.as_bytes(),
            ))),
        }
    }

    fn id(generation: u64) -> String {
        format!("{SET}/1/{generation}")
    }

    #[tokio::test]
    async fn a_credential_set_is_answered_at_once_and_reported_in_the_next_hello() {
        let ca = testpki::ca_named("loop CA 9");
        let mut cp = FakeCp::start(&ca).await;
        let node = start("client-credentials", &cp, ca);
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        node.event("managed_connected", |_| true).await;

        let set = proto::CredentialSet {
            key_set_id: "stream-lane".into(),
            kind: proto::CredentialKind::ApiKey as i32,
            epoch: 4,
            generation: 9,
            issued_at_unix: 1_000,
            content_sha256: gateway_policy::credential_set::SetData::default()
                .digest()
                .to_vec(),
            ..Default::default()
        };
        cp.send(proto::ControlMessage {
            payload: Some(control_message::Payload::CredentialSet(set)),
        });
        let answer = cp.credential_result(stream).await;
        assert_eq!(
            (
                answer.node_id.as_str(),
                answer.key_set_id.as_str(),
                answer.epoch,
                answer.generation,
                answer.status
            ),
            ("edge-1", "stream-lane", 4, 9, ApplyStatus::Ack as i32)
        );

        // A beacon is not answered, and a delta that does not fit is NACKed.
        cp.send(proto::ControlMessage {
            payload: Some(control_message::Payload::CredentialStatus(
                proto::CredentialSetStatus {
                    key_set_id: "stream-lane".into(),
                    epoch: 4,
                    generation: 9,
                },
            )),
        });
        cp.send(proto::ControlMessage {
            payload: Some(control_message::Payload::CredentialDelta(
                proto::CredentialDelta {
                    key_set_id: "stream-lane".into(),
                    epoch: 4,
                    base_generation: 3,
                    generation: 10,
                    result_sha256: vec![0; 32],
                    ..Default::default()
                },
            )),
        });
        let refused = cp.credential_result(stream).await;
        assert_eq!(refused.status, ApplyStatus::Nack as i32);
        assert_eq!(refused.errors[0].code, "CREDENTIAL_BASE_MISMATCH");

        // The next Hello reports what the node holds in memory.
        cp.close(14, "shutting_down");
        let (second, _) = cp.opened().await;
        let hello = cp.hello(second).await;
        let held = hello
            .credential_state
            .iter()
            .find(|s| s.key_set_id == "stream-lane")
            .expect("the held set is reported");
        assert_eq!((held.epoch, held.generation), (4, 9));
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn one_snapshot_is_in_flight_and_only_the_newest_queued_one_follows() {
        let ca = testpki::ca_named("loop CA 1");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start("client-inflight", &cp, ca);

        let (stream, serial) = cp.opened().await;
        assert_eq!(serial, "2");
        let hello = cp.hello(stream).await;
        assert_eq!(
            (hello.node_id.as_str(), hello.deployment_set_id.as_str()),
            ("edge-1", "")
        );
        assert!(hello.active_revision.is_none());
        node.event("managed_connected", |_| true).await;
        assert!(node.status.is_connected());

        cp.send(snap(1));
        assert_eq!(node.called().await, id(1));
        cp.send(snap(2));
        cp.send(snap(3));
        // Heartbeats keep flowing while the apply blocks, and the idle
        // timer (700 ms) is reset by the control plane's own messages.
        let first = cp.heartbeat(stream).await;
        for _ in 0..3 {
            cp.send(proto::ControlMessage {
                payload: Some(control_message::Payload::Heartbeat(proto::Heartbeat {
                    sequence: 1,
                })),
            });
            tokio::time::sleep(Duration::from_millis(300)).await;
        }
        assert!(cp.heartbeat(stream).await > first);
        assert!(node.called.try_recv().is_err(), "a second apply started");

        node.release.send(ApplyOutcome::Applied).unwrap();
        let ack = cp.apply_result(stream).await;
        assert_eq!(
            (ack.status, ack.attempted_snapshot_id.as_str()),
            (ApplyStatus::Ack as i32, id(1).as_str())
        );
        // Generation 2 was replaced by 3 while waiting.
        assert_eq!(node.called().await, id(3));
        node.release
            .send(ApplyOutcome::Rejected(vec![ApplyFailure::new(
                "RESTART_REQUIRED",
                "/spec/listeners/0/address",
                "a listener changed",
            )]))
            .unwrap();
        let nack = cp.apply_result(stream).await;
        assert_eq!(nack.status, ApplyStatus::Nack as i32);
        assert_eq!(nack.attempted_snapshot_id, id(3));
        assert_eq!(nack.active_revision.unwrap().generation, 1);
        assert_eq!(nack.errors[0].code, "RESTART_REQUIRED");

        assert_eq!(node.gate.most.load(Ordering::SeqCst), 1);
        assert_eq!(node.status.active_numbers(), (1, 1));
        assert_eq!(
            (
                node.status.apply_ack.load(Ordering::Relaxed),
                node.status.apply_nack.load(Ordering::Relaxed)
            ),
            (1, 1)
        );
        let json = node.status.to_json();
        assert_eq!(json["last_apply"]["snapshot_id"], id(3));
        assert_eq!(json["last_apply"]["errors"][0]["code"], "RESTART_REQUIRED");
        assert_eq!(json["identity"]["serial"], "2");
        assert_eq!(json["deployment_set_id"], SET);

        let started = Instant::now();
        assert!(node.handle.shutdown(Duration::from_secs(1)));
        assert!(started.elapsed() < Duration::from_secs(1));
    }

    /// The source kind reaches the fencing through `spawn_with`: a node whose
    /// bootstrap says `kubernetes` refuses a control-plane snapshot on the
    /// real stream, applies nothing and keeps waiting.
    #[tokio::test]
    async fn a_node_started_for_the_kubernetes_source_refuses_a_control_plane_snapshot() {
        let ca = testpki::ca_named("loop CA source kind");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_from(
            "client-source-kind",
            &cp,
            ca,
            None,
            fast(),
            crate::clock::SystemClock::shared(),
            SourceKind::Kubernetes,
            |_, _| (None, Startup::default()),
        );
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;

        cp.send(snap(1));
        let nack = cp.apply_result(stream).await;
        assert_eq!(nack.status, ApplyStatus::Nack as i32);
        assert_eq!(nack.errors[0].code, envelope::SOURCE_KIND_MISMATCH);
        assert_eq!(nack.errors[0].pointer, "/revision/source_id");
        assert!(node.called.try_recv().is_err(), "the snapshot was applied");
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn silence_ends_the_stream_and_each_reconnect_rereads_the_identity() {
        let ca = testpki::ca_named("loop CA 2");
        let mut cp = FakeCp::start(&ca).await;
        let node = start("client-silence", &cp, ca);
        let (stream, serial) = cp.opened().await;
        assert_eq!(serial, "2");
        cp.hello(stream).await;

        // Rotation on disk; the control plane then goes silent.
        node.rotate("edge-1", 3);
        let (level, fields) = node
            .event("managed_disconnected", |f| {
                f["reason"] == "UNAVAILABLE heartbeat_timeout"
            })
            .await;
        assert_eq!(level, EventLevel::Warn);
        assert!(fields["retry_in_ms"].as_u64().unwrap() <= 1000);
        let (stream, serial) = cp.opened().await;
        assert_eq!(serial, "3", "the reconnect uses the rotated files");
        cp.hello(stream).await;
        assert_eq!(node.status.to_json()["identity"]["serial"], "3");
        assert!(node.status.reconnects.load(Ordering::Relaxed) >= 1);

        // A re-read naming another node keeps the current pair.
        node.rotate("edge-2", 4);
        cp.close(14, "shutting_down");
        node.event("managed_disconnected", |f| {
            f["reason"] == "UNAVAILABLE shutting_down"
        })
        .await;
        let (level, fields) = node.event("identity_reload_failed", |_| true).await;
        assert_eq!(
            (level, fields["code"].as_str()),
            (EventLevel::Warn, Some(identity::IDENTITY_CHANGED))
        );
        let (_, serial) = cp.opened().await;
        assert_eq!(serial, "3");
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn an_outcome_after_the_stream_ended_still_moves_the_active_revision() {
        let ca = testpki::ca_named("loop CA 3");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_with("client-late", &cp, ca, None, patient());
        let (first, _) = cp.opened().await;
        cp.hello(first).await;
        cp.send(snap(1));
        assert_eq!(node.called().await, id(1));

        // The stream ends during the apply; the node reconnects.
        cp.close(14, "shutting_down");
        let (second, _) = cp.opened().await;
        assert!(cp.hello(second).await.active_revision.is_none());
        node.release.send(ApplyOutcome::Applied).unwrap();
        node.event("managed_apply", |f| f["snapshot_id"] == id(1))
            .await;
        assert_eq!(node.status.active_numbers(), (1, 1));
        // That result belonged to the first stream; none is sent here.
        assert!(cp.quiet_for(second, Duration::from_millis(300)).await);

        // The newest snapshot again (as on every new stream): ACK, no apply.
        cp.send(snap(1));
        let ack = cp.apply_result(second).await;
        assert_eq!(
            (ack.status, ack.attempted_snapshot_id.as_str()),
            (ApplyStatus::Ack as i32, id(1).as_str())
        );
        assert!(
            node.called.try_recv().is_err(),
            "a duplicate was re-applied"
        );

        // SIGHUP: a new stream at once, whose Hello reports the revision.
        let asked = Instant::now();
        node.handle.reconnect_now();
        let (third, _) = cp.opened().await;
        assert!(asked.elapsed() < Duration::from_millis(500));
        let hello = cp.hello(third).await;
        assert_eq!(hello.active_revision.unwrap().generation, 1);
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    // ---- C3: startup wait, cache fallback, cache writes, contact ----

    fn rejected(code: &str) -> ApplyOutcome {
        ApplyOutcome::Rejected(vec![ApplyFailure::new(code, "", "refused")])
    }

    #[tokio::test]
    async fn the_cache_serves_when_the_wait_ends_and_the_control_plane_confirms_it() {
        let ca = testpki::ca_named("cache CA 1");
        let mut cp = FakeCp::start(&ca).await;
        // Taken before the client starts its 300 ms wait: a lower bound
        // that a slow connect cannot break.
        let started = Instant::now();
        let mut node = start_full("cache-wait", &cp, ca, None, patient(), |_| {
            (None, cached_seven(Duration::from_millis(300)))
        });
        let (first, _) = cp.opened().await;
        assert!(
            cp.hello(first).await.active_revision.is_none(),
            "the floor is not reported"
        );
        assert_eq!(node.called().await, id(7));
        assert!(started.elapsed() >= Duration::from_millis(300));
        node.event("startup_wait_expired", |f| f["generation"] == 7)
            .await;
        node.release.send(ApplyOutcome::Applied).unwrap();
        node.event("cache_applied", |f| f["generation"] == 7).await;
        assert_eq!(node.status.to_json()["state"], "active_from_cache");
        assert_eq!(
            node.status.apply_ack.load(Ordering::Relaxed),
            0,
            "no ACK for the cache"
        );

        // It reconnects at once; the new Hello reports the cached revision,
        // and the control plane's resend is a duplicate: ACK, no re-apply.
        let (second, _) = cp.opened().await;
        assert_eq!(
            cp.hello(second).await.active_revision.unwrap().generation,
            7
        );
        cp.send(snap(7));
        let ack = cp.apply_result(second).await;
        assert_eq!(ack.status, ApplyStatus::Ack as i32);
        assert!(node.called.try_recv().is_err());
        assert_eq!(node.status.to_json()["state"], "active");
        assert!(
            node.staleness.last_contact_wall_ms().is_some(),
            "a message is contact"
        );
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn a_snapshot_in_time_is_applied_and_cached_and_the_cache_is_not_used() {
        let ca = testpki::ca_named("cache CA 2");
        let mut cp = FakeCp::start(&ca).await;
        // Silence from the control plane must not end the stream while the
        // apply is held: this test is about the cache, not about reconnecting.
        let mut node = start_full("cache-in-time", &cp, ca, None, patient(), |dir| {
            (
                Some(cache_in(dir)),
                cached_seven(Duration::from_millis(300)),
            )
        });
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        let mut eight = snap(8);
        if let Some(control_message::Payload::Snapshot(s)) = eight.payload.as_mut() {
            s.max_stale_seconds = 1800;
        }
        cp.send(eight);
        assert_eq!(node.called().await, id(8));
        // Held past the deadline: the cache must not start meanwhile.
        tokio::time::sleep(Duration::from_millis(500)).await;
        node.release.send(ApplyOutcome::Applied).unwrap();
        assert_eq!(
            cp.apply_result(stream).await.status,
            ApplyStatus::Ack as i32
        );
        assert!(cp.quiet_for(stream, Duration::from_millis(400)).await);
        assert!(node.called.try_recv().is_err(), "the cache was applied");
        assert_eq!(node.staleness.limit_seconds(), 1800);
        let status = node.status.to_json();
        assert_eq!(status["state"], "active");
        assert_eq!(node.status.cache_writes_ok.load(Ordering::Relaxed), 1);
        let load = cache_in(&node.dir).load();
        assert_eq!(
            load.revision.unwrap().generation,
            8,
            "written before the ACK"
        );
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn a_failed_cache_write_still_acks_and_is_counted() {
        let ca = testpki::ca_named("cache CA 11");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_full("cache-write-fails", &cp, ca, None, patient(), |dir| {
            let cache = cache_in(dir);
            // The final name is a non-empty directory, so the rename fails,
            // even for root.
            let taken = dir.join("cache").join(cache::SNAPSHOT_FILE);
            std::fs::create_dir(&taken).unwrap();
            std::fs::write(taken.join("keep"), b"x").unwrap();
            (Some(cache), Startup::default())
        });
        node.status.configure(
            crate::status::Settings {
                cache_enabled: true,
                cache_directory: node.dir.join("cache").display().to_string(),
                wait_seconds: 0,
                health_address: None,
            },
            Arc::clone(&node.staleness),
        );
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        cp.send(snap(1));
        assert_eq!(node.called().await, id(1));
        node.release.send(ApplyOutcome::Applied).unwrap();
        let ack = cp.apply_result(stream).await;
        assert_eq!(
            ack.status,
            ApplyStatus::Ack as i32,
            "a write failure is no NACK"
        );
        let (level, fields) = node.event("cache_write_failed", |_| true).await;
        assert_eq!(level, EventLevel::Error);
        assert!(fields["io"].is_string());
        assert_eq!(fields.as_object().unwrap().len(), 1, "no path in the event");
        assert_eq!(node.status.cache_writes_error.load(Ordering::Relaxed), 1);
        assert_eq!(node.status.cache_writes_ok.load(Ordering::Relaxed), 0);
        let cache = &node.status.to_json()["cache"];
        assert_eq!(cache["last_write_error"], fields["io"]);
        assert!(cache["last_write_at_ms"].is_i64());
        assert_eq!(node.status.to_json()["state"], "active");
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn a_heartbeat_alone_is_contact_and_sends_are_not() {
        let ca = testpki::ca_named("cache CA 12");
        let mut cp = FakeCp::start(&ca).await;
        // A silent control plane must not end the stream meanwhile.
        let node = start_with("contact-heartbeat", &cp, ca, None, patient());
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        // The node's own heartbeats (every 100 ms here) are no contact.
        cp.heartbeat(stream).await;
        cp.heartbeat(stream).await;
        assert!(node.staleness.last_contact_wall_ms().is_none());
        cp.send(proto::ControlMessage {
            payload: Some(control_message::Payload::Heartbeat(proto::Heartbeat {
                sequence: 1,
            })),
        });
        let deadline = Instant::now() + WAIT;
        while node.staleness.last_contact_wall_ms().is_none() {
            assert!(Instant::now() < deadline, "a heartbeat was no contact");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn a_permanent_nack_of_the_same_source_serves_the_cache_at_once() {
        let ca = testpki::ca_named("cache CA 3");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_full("cache-stale-cp", &cp, ca, None, fast(), |_| {
            (None, cached_seven(Duration::from_secs(60)))
        });
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        cp.send(snap(6));
        let nack = cp.apply_result(stream).await;
        assert_eq!(nack.errors[0].code, fence::GENERATION_STALE);
        assert_eq!(node.called().await, id(7), "long before the 60 s wait");
        node.release.send(ApplyOutcome::Applied).unwrap();
        let (second, _) = cp.opened().await;
        assert_eq!(
            cp.hello(second).await.active_revision.unwrap().generation,
            7
        );
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn a_nack_without_codes_is_not_temporary() {
        let ca = testpki::ca_named("cache CA 10");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_full("cache-no-codes", &cp, ca, None, patient(), |_| {
            (None, cached_seven(Duration::from_secs(60)))
        });
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        cp.send(snap(8));
        assert_eq!(node.called().await, id(8));
        node.release.send(ApplyOutcome::Rejected(vec![])).unwrap();
        let nack = cp.apply_result(stream).await;
        assert_eq!(nack.status, ApplyStatus::Nack as i32);
        assert!(nack.errors.is_empty());
        assert_eq!(node.called().await, id(7), "long before the 60 s wait");
        node.release.send(ApplyOutcome::Applied).unwrap();
        node.event("cache_applied", |f| f["generation"] == 7).await;
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    /// The wait of the two tests below: long enough that connect, Hello and
    /// a NACK round trip always finish before it, even on a loaded runner.
    const LONG_WAIT: Duration = Duration::from_secs(5);

    /// `fast()`, but a silent control plane does not end the stream.
    fn patient() -> Timing {
        Timing {
            idle: Duration::from_secs(30),
            ..fast()
        }
    }

    #[tokio::test]
    async fn a_temporary_nack_keeps_waiting_until_the_deadline() {
        let ca = testpki::ca_named("cache CA 4");
        let mut cp = FakeCp::start(&ca).await;
        // Taken before the client starts its wait (a lower bound).
        let started = Instant::now();
        let mut node = start_full("cache-temporary", &cp, ca, None, patient(), |_| {
            (None, cached_seven(LONG_WAIT))
        });
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        // Same source, temporary NACK: the cache still waits for its deadline.
        cp.send(snap(8));
        assert_eq!(node.called().await, id(8));
        node.release.send(rejected("RELOAD_BUSY")).unwrap();
        assert_eq!(
            cp.apply_result(stream).await.status,
            ApplyStatus::Nack as i32
        );
        // Served at the deadline, not at once (a permanent code would), and
        // not dropped.
        assert_eq!(node.called().await, id(7));
        assert!(started.elapsed() >= LONG_WAIT, "served before the deadline");
        let (_, expired) = node.event("startup_wait_expired", |_| true).await;
        assert_eq!(expired["generation"], 7);
        node.release.send(ApplyOutcome::Applied).unwrap();
        node.event("cache_applied", |f| f["generation"] == 7).await;
        assert_eq!(node.status.to_json()["state"], "active_from_cache");
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn another_source_during_the_wait_rules_the_cache_out() {
        let ca = testpki::ca_named("cache CA 9");
        let mut cp = FakeCp::start(&ca).await;
        let started = Instant::now();
        let mut node = start_full("cache-moved", &cp, ca, None, patient(), |_| {
            (None, cached_seven(LONG_WAIT))
        });
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        // A temporary NACK of its own source keeps the cache waiting ...
        cp.send(snap(8));
        assert_eq!(node.called().await, id(8));
        node.release.send(rejected("RELOAD_BUSY")).unwrap();
        assert_eq!(
            cp.apply_result(stream).await.status,
            ApplyStatus::Nack as i32
        );
        // ... and another source arriving before the deadline rules it out.
        cp.send(moved(1));
        assert_eq!(node.called().await, moved_id(1));
        node.event("source_changed", |_| true).await;
        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
        assert_eq!(
            cp.apply_result(stream).await.status,
            ApplyStatus::Nack as i32
        );
        // Quiet well past the deadline: the old set's cache is never used.
        let past = started + LONG_WAIT + Duration::from_millis(700);
        tokio::time::sleep_until(past.into()).await;
        assert!(
            node.called.try_recv().is_err(),
            "the old set's cache was used"
        );
        assert_eq!(node.status.to_json()["state"], "waiting_for_snapshot");
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn a_failed_cache_apply_is_retried_on_sighup() {
        let ca = testpki::ca_named("cache CA 5");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_full("cache-retry", &cp, ca, None, fast(), |_| {
            (None, cached_seven(Duration::ZERO))
        });
        assert_eq!(node.called().await, id(7));
        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
        let (_, failed) = node
            .event("cache_apply_failed", |f| {
                f["error_codes"][0] == "TLS_UNAVAILABLE"
            })
            .await;
        assert_eq!(failed["error_codes"].as_array().unwrap().len(), 1);
        assert_eq!(node.status.to_json()["state"], "waiting_for_snapshot");
        node.handle.reconnect_now();
        assert_eq!(node.called().await, id(7));
        node.release.send(ApplyOutcome::Applied).unwrap();
        node.event("cache_applied", |_| true).await;
        assert_eq!(node.status.to_json()["state"], "active_from_cache");
        let _ = cp.opened().await;
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    /// `other_set(1, generation)` as a control message.
    fn moved(generation: u64) -> proto::ControlMessage {
        proto::ControlMessage {
            payload: Some(control_message::Payload::Snapshot(tests::other_set(
                1, generation,
            ))),
        }
    }

    fn moved_id(generation: u64) -> String {
        format!("{}/1/{generation}", tests::OTHER_SET)
    }

    /// After the cache was ruled out by another source and nothing serves,
    /// SIGHUP must not hand the old set's cache to the pipeline: the next
    /// apply after the reconnect is the control plane's own snapshot.
    async fn sighup_never_serves_the_old_set(node: &mut Node, cp: &mut FakeCp) {
        node.handle.reconnect_now();
        let (stream, _) = cp.opened().await;
        assert!(cp.hello(stream).await.active_revision.is_none());
        cp.send(moved(2));
        assert_eq!(
            node.called().await,
            moved_id(2),
            "the old set's cache was handed to the pipeline again"
        );
        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
        assert_eq!(
            cp.apply_result(stream).await.status,
            ApplyStatus::Nack as i32
        );
        assert!(cp.quiet_for(stream, Duration::from_millis(300)).await);
        assert!(node.called.try_recv().is_err());
        assert_eq!(node.status.to_json()["state"], "waiting_for_snapshot");
    }

    #[tokio::test]
    async fn another_source_after_a_failed_cache_apply_rules_the_cache_out_for_good() {
        let ca = testpki::ca_named("cache CA 6");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_full("cache-failed-moved", &cp, ca, None, patient(), |_| {
            (None, cached_seven(Duration::ZERO))
        });
        assert_eq!(node.called().await, id(7));
        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
        node.event("cache_apply_failed", |_| true).await;
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        // Row 2a: the moved snapshot is accepted, and its apply fails too.
        cp.send(moved(1));
        assert_eq!(node.called().await, moved_id(1));
        node.event("source_changed", |_| true).await;
        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
        assert_eq!(
            cp.apply_result(stream).await.status,
            ApplyStatus::Nack as i32
        );
        sighup_never_serves_the_old_set(&mut node, &mut cp).await;
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn another_source_during_the_cache_apply_rules_the_cache_out_for_good() {
        let ca = testpki::ca_named("cache CA 7");
        let mut cp = FakeCp::start(&ca).await;
        let mut node = start_full("cache-applying-moved", &cp, ca, None, patient(), |_| {
            (None, cached_seven(Duration::ZERO))
        });
        // The cache is in the pipeline when the moved snapshot arrives.
        assert_eq!(node.called().await, id(7));
        let (stream, _) = cp.opened().await;
        cp.hello(stream).await;
        cp.send(moved(1));
        let deadline = Instant::now() + WAIT;
        while node.staleness.last_contact_wall_ms().is_none() {
            assert!(
                Instant::now() < deadline,
                "the moved snapshot never arrived"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
        node.event("cache_apply_failed", |_| true).await;
        assert_eq!(node.called().await, moved_id(1));
        node.event("source_changed", |_| true).await;
        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
        assert_eq!(
            cp.apply_result(stream).await.status,
            ApplyStatus::Nack as i32
        );
        sighup_never_serves_the_old_set(&mut node, &mut cp).await;
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn a_cache_that_turns_stale_during_the_wait_is_not_applied() {
        let ca = testpki::ca_named("cache CA 8");
        let mut cp = FakeCp::start(&ca).await;
        // Wall time as the system's, so only the test clock can age it.
        let loaded_at = now_ms() as i64;
        let clock = crate::clock::TestClock::new(loaded_at);
        let on = Arc::clone(&clock) as Arc<dyn crate::clock::Clock>;
        // The control plane stays silent (no contact), and the stream stays
        // open through the wait.
        let quiet = Timing {
            idle: Duration::from_secs(30),
            ..fast()
        };
        let mut node = start_on("cache-stale-wait", &cp, ca, None, quiet, on, |_, s| {
            let mut startup = cached_seven(Duration::from_secs(2));
            startup.cached.as_mut().unwrap().max_stale_seconds = 1800;
            // Fresh at load: the last contact is now.
            s.restore(loaded_at);
            (None, startup)
        });
        node.status.configure(
            crate::status::Settings {
                cache_enabled: true,
                cache_directory: node.dir.join("cache").display().to_string(),
                wait_seconds: 2,
                health_address: None,
            },
            Arc::clone(&node.staleness),
        );
        node.status.cache_loaded(&cache::CacheLoad {
            at_ms: loaded_at,
            result: cache::LoadResult::Servable,
            reason: None,
            revision: Some(key_of(1, 7, br#"{"generation":7}"#)),
            stored_at_ms: Some(loaded_at),
            snapshot: None,
            last_contact_ms: Some(loaded_at),
        });
        // The limit passes during the wait, with no message from the
        // control plane to renew the anchor.
        clock.advance(Duration::from_secs(1800));
        let (stream, _) = cp.opened().await;
        assert!(cp.hello(stream).await.active_revision.is_none());
        let (level, _) = node
            .event("cache_rejected", |f| {
                f["file"] == cache::SNAPSHOT_FILE && f["reason"] == "stale"
            })
            .await;
        assert_eq!(level, EventLevel::Warn);
        assert!(cp.quiet_for(stream, Duration::from_millis(300)).await);
        assert!(node.called.try_recv().is_err(), "a stale cache was applied");
        let status = node.status.to_json();
        assert_eq!(status["state"], "waiting_for_snapshot");
        // Shown as if check 8 had failed at load (spec §10.4 step 4).
        let load = &status["cache"]["last_load"];
        assert_eq!(
            (&load["result"], &load["reason"]),
            (&json!("intact"), &json!("stale"))
        );
        // The fencing state is kept: the floor still fences, unreported.
        cp.send(snap(6));
        let nack = cp.apply_result(stream).await;
        assert_eq!(nack.errors[0].code, fence::GENERATION_STALE);
        assert!(nack.active_revision.is_none());
        assert!(node.called.try_recv().is_err());
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn refusals_are_errors_and_shutdown_is_prompt_while_connecting() {
        let ca = testpki::ca_named("loop CA 4");
        let cp = FakeCp::start(&ca).await;
        cp.refuse(7, "node_not_registered");
        let node = start("client-refused", &cp, ca);
        let (level, _) = node
            .event("managed_disconnected", |f| {
                f["reason"] == "PERMISSION_DENIED node_not_registered"
            })
            .await;
        assert_eq!(level, EventLevel::Error);
        let json = node.status.to_json();
        assert_eq!(json["control_plane"]["connected"], false);
        assert_eq!(
            json["control_plane"]["last_error"],
            "PERMISSION_DENIED node_not_registered"
        );
        assert!(
            json["control_plane"]["next_attempt_at_ms"]
                .as_u64()
                .unwrap()
                > 0
        );
        assert!(node.handle.shutdown(Duration::from_secs(1)));

        // A peer that accepts TCP and never answers the TLS handshake.
        let hole = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = hole.local_addr().unwrap().port();
        let held = tokio::spawn(async move {
            let mut kept = Vec::new();
            while let Ok((tcp, _)) = hole.accept().await {
                kept.push(tcp);
            }
        });
        let ca = testpki::ca_named("loop CA 5");
        let silent = FakeCp::start(&ca).await;
        let node = start("client-hole", &FakeCp { port, ..silent }, ca);
        tokio::time::sleep(Duration::from_millis(300)).await;
        let started = Instant::now();
        assert!(node.handle.shutdown(Duration::from_secs(1)));
        assert!(started.elapsed() < Duration::from_millis(500));
        held.abort();
    }

    /// The `retry_in_ms` of the first `n` `managed_client_failed` lines.
    async fn crash_delays(node: &Node, n: usize) -> Vec<u64> {
        let deadline = Instant::now() + WAIT;
        loop {
            let found: Vec<u64> = node
                .seen
                .lock()
                .unwrap()
                .iter()
                .filter(|(_, name, _)| name == "managed_client_failed")
                .map(|(_, _, f)| f["retry_in_ms"].as_u64().expect("a retry delay"))
                .collect();
            if found.len() >= n {
                return found[..n].to_vec();
            }
            assert!(Instant::now() < deadline, "{} crashes of {n}", found.len());
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    }

    #[tokio::test]
    async fn a_panic_after_serving_restarts_the_client_and_it_reconnects() {
        let ca = testpki::ca_named("loop CA 6");
        let mut cp = FakeCp::start(&ca).await;
        let node = start_with(
            "client-panic",
            &cp,
            ca,
            Some(panic_on("managed_connected", 1)),
            fast(),
        );
        let (stream, _) = cp.opened().await;
        let before = now_ms();
        cp.hello(stream).await;
        // The stream was open (connected) when the client thread panicked.
        let (level, fields) = node.event("managed_client_failed", |_| true).await;
        assert_eq!(
            (level, &fields["reason"]),
            (EventLevel::Error, &json!("panic"))
        );
        let retry = fields["retry_in_ms"].as_u64().unwrap();
        assert!((500..=1000).contains(&retry), "the first backoff: {fields}");

        // Disconnected, with a real next attempt, until the new stream's
        // Hello is answered.
        assert!(!node.status.is_connected(), "managed_connected stays 1");
        let json = node.status.to_json();
        assert_eq!(json["control_plane"]["connected"], false);
        assert_eq!(json["control_plane"]["last_error"], CLIENT_FAILED);
        let next = json["control_plane"]["next_attempt_at_ms"]
            .as_u64()
            .expect("a next attempt");
        assert!(next >= before + retry, "{next} < {before} + {retry}");

        // The restarted client reconnects.
        let (second, _) = cp.opened().await;
        assert!(second > stream);
        cp.hello(second).await;
        let deadline = Instant::now() + WAIT;
        while !node.status.is_connected() {
            assert!(Instant::now() < deadline, "never connected again");
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        let json = node.status.to_json();
        assert_eq!(json["control_plane"]["last_error"], Value::Null);
        assert_eq!(json["control_plane"]["next_attempt_at_ms"], Value::Null);
        assert_eq!(node.status.reconnects.load(Ordering::Relaxed), 1);
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn consecutive_crashes_back_off_and_a_stable_stream_starts_over() {
        let ca = testpki::ca_named("loop CA 8");
        let mut cp = FakeCp::start(&ca).await;
        // The idle timer is not under test: a stalled runner must not end
        // the streams before the delays are read.
        let timing = Timing {
            stable: Duration::from_millis(300),
            ..patient()
        };
        // Two crashes right after Hello, then one in a stream that had
        // stayed open longer than `stable`.
        let connected = panic_on("managed_connected", 2);
        let applied = panic_on("managed_apply", 1);
        let panics: Panics = Arc::new(move |name| connected(name) || applied(name));
        let mut node = start_with("client-crashes", &cp, ca, Some(panics), timing);
        for _ in 0..2 {
            let (stream, _) = cp.opened().await;
            cp.hello(stream).await;
        }
        let (third, _) = cp.opened().await;
        cp.hello(third).await;
        tokio::time::sleep(Duration::from_millis(400)).await;
        cp.send(snap(1));
        assert_eq!(node.called().await, id(1));
        node.release.send(ApplyOutcome::Applied).unwrap();

        let delays = crash_delays(&node, 3).await;
        assert!((500..=1000).contains(&delays[0]), "{delays:?}");
        assert!((1000..=2000).contains(&delays[1]), "grows: {delays:?}");
        assert!(
            (500..=1000).contains(&delays[2]),
            "a stable stream resets: {delays:?}"
        );

        // The active revision survived the restart: the next Hello has it.
        let (fourth, _) = cp.opened().await;
        let hello = cp.hello(fourth).await;
        assert_eq!(hello.active_revision.unwrap().generation, 1);
        assert_eq!(node.status.active_numbers(), (1, 1));
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    #[tokio::test]
    async fn only_time_after_hello_was_answered_counts_as_a_stable_stream() {
        let ca = testpki::ca_named("loop CA 7");
        let mut cp = FakeCp::start(&ca).await;
        // Each answer to Hello takes 500 ms; the stream then ends at once.
        cp.answer_after(Duration::from_millis(500));
        // The idle timer is not under test: a stalled runner must not end
        // the streams before the delays are read.
        let timing = Timing {
            stable: Duration::from_millis(300),
            ..patient()
        };
        let node = start_with("client-stable", &cp, ca, None, timing);
        let mut delays = Vec::new();
        for _ in 0..2 {
            let (stream, _) = cp.opened().await;
            cp.hello(stream).await;
            cp.close(14, "shutting_down");
            let before = delays.len();
            loop {
                let found: Vec<u64> = node
                    .seen
                    .lock()
                    .unwrap()
                    .iter()
                    .filter(|(_, n, _)| n == "managed_disconnected")
                    .map(|(_, _, f)| f["retry_in_ms"].as_u64().unwrap())
                    .collect();
                if found.len() > before {
                    delays = found;
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        }
        // Not reset: the second failure in a row waits b = 2 s, jittered.
        assert!(delays[0] <= 1000, "{delays:?}");
        assert!(delays[1] >= 1000, "{delays:?}");
        assert!(node.handle.shutdown(Duration::from_secs(1)));
    }

    /// A control plane speaking just enough gRPC over `h2` and OpenSSL:
    /// it requires a client certificate from the test CA and reports what
    /// the node sends.
    mod fake {
        use std::pin::Pin;
        use std::sync::Mutex;
        use std::sync::atomic::AtomicU64;

        use bytes::{Buf, BufMut, Bytes, BytesMut};
        use openssl::ssl::{
            AlpnError, Ssl, SslAcceptor, SslMethod, SslVerifyMode, select_next_proto,
        };
        use prost::Message;
        use tokio::net::TcpListener;
        use tokio_openssl::SslStream;

        use super::*;

        pub enum Wire {
            Opened(u64, String),
            Message(u64, Box<proto::NodeMessage>),
        }

        pub enum Out {
            Send(Box<proto::ControlMessage>),
            Close(i32, &'static str),
        }

        type Current = Arc<Mutex<Option<mpsc::UnboundedSender<Out>>>>;
        type Refusal = Arc<Mutex<Option<(i32, &'static str)>>>;
        type Delay = Arc<Mutex<Duration>>;

        pub struct FakeCp {
            pub port: u16,
            pub wire: mpsc::UnboundedReceiver<Wire>,
            pub current: Current,
            pub refusal: Refusal,
            pub delay: Delay,
        }

        fn serial_of(cert: &openssl::x509::X509Ref) -> String {
            let hex = cert
                .serial_number()
                .to_bn()
                .unwrap()
                .to_hex_str()
                .unwrap()
                .to_lowercase();
            hex.trim_start_matches('0').to_string()
        }

        impl FakeCp {
            pub async fn start(ca: &Ca) -> FakeCp {
                let now = identity::now_ms() as i64 / 1000;
                let key = testpki::key();
                let cert =
                    testpki::server_leaf(ca, "cp.test", "127.0.0.1", (now - DAY, now + DAY), &key);
                let mut builder =
                    SslAcceptor::mozilla_intermediate_v5(SslMethod::tls_server()).unwrap();
                builder.set_certificate(&cert).unwrap();
                builder.set_private_key(&key).unwrap();
                builder.cert_store_mut().add_cert(ca.cert.clone()).unwrap();
                builder.set_verify(SslVerifyMode::PEER | SslVerifyMode::FAIL_IF_NO_PEER_CERT);
                builder.set_alpn_select_callback(|_, offered| {
                    select_next_proto(b"\x02h2", offered).ok_or(AlpnError::NOACK)
                });
                let acceptor = Arc::new(builder.build());
                let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
                let port = listener.local_addr().unwrap().port();
                let (wire_tx, wire) = mpsc::unbounded_channel();
                let current: Current = Arc::new(Mutex::new(None));
                let refusal: Refusal = Arc::new(Mutex::new(None));
                let delay: Delay = Arc::new(Mutex::new(Duration::ZERO));
                let streams = Arc::new(AtomicU64::new(0));
                let (c, r, d) = (
                    Arc::clone(&current),
                    Arc::clone(&refusal),
                    Arc::clone(&delay),
                );
                tokio::spawn(async move {
                    while let Ok((tcp, _)) = listener.accept().await {
                        let acceptor = Arc::clone(&acceptor);
                        let (wire_tx, c, r, d) = (
                            wire_tx.clone(),
                            Arc::clone(&c),
                            Arc::clone(&r),
                            Arc::clone(&d),
                        );
                        let streams = Arc::clone(&streams);
                        tokio::spawn(async move {
                            let ssl = Ssl::new(acceptor.context()).unwrap();
                            let mut tls = SslStream::new(ssl, tcp).unwrap();
                            if Pin::new(&mut tls).accept().await.is_err() {
                                return;
                            }
                            let serial = tls
                                .ssl()
                                .peer_certificate()
                                .map(|c| serial_of(&c))
                                .unwrap_or_default();
                            let Ok(mut conn) = h2::server::handshake(tls).await else {
                                return;
                            };
                            while let Some(Ok((request, respond))) = conn.accept().await {
                                let n = streams.fetch_add(1, Ordering::SeqCst) + 1;
                                tokio::spawn(rpc(
                                    n,
                                    serial.clone(),
                                    request,
                                    respond,
                                    wire_tx.clone(),
                                    Arc::clone(&c),
                                    Arc::clone(&r),
                                    *d.lock().unwrap(),
                                ));
                            }
                        });
                    }
                });
                FakeCp {
                    port,
                    wire,
                    current,
                    refusal,
                    delay,
                }
            }

            /// Every later stream's response headers (the answer to Hello)
            /// are sent only after `delay`.
            pub fn answer_after(&self, delay: Duration) {
                *self.delay.lock().unwrap() = delay;
            }

            /// The next stream is refused with this gRPC status (trailers only).
            pub fn refuse(&self, code: i32, message: &'static str) {
                *self.refusal.lock().unwrap() = Some((code, message));
            }

            fn out(&self, out: Out) {
                let current = self.current.lock().unwrap();
                let _ = current.as_ref().expect("an open stream").send(out);
            }

            pub fn send(&self, message: proto::ControlMessage) {
                self.out(Out::Send(Box::new(message)));
            }

            /// Ends the current stream with this gRPC status.
            pub fn close(&self, code: i32, message: &'static str) {
                self.out(Out::Close(code, message));
            }

            async fn next(&mut self) -> Wire {
                tokio::time::timeout(WAIT, self.wire.recv())
                    .await
                    .expect("the node in time")
                    .expect("the server is alive")
            }

            /// The next stream opened: its number and the peer serial.
            pub async fn opened(&mut self) -> (u64, String) {
                loop {
                    if let Wire::Opened(n, serial) = self.next().await {
                        return (n, serial);
                    }
                }
            }

            /// The next payload on `stream`, within one `WAIT` in all. Without
            /// the overall deadline a node that keeps reconnecting (a
            /// `fast()` idle timeout with a silent fake) feeds `next()` with
            /// other streams' messages forever, and a regression hangs to the
            /// job timeout instead of failing here.
            async fn payload(&mut self, stream: u64) -> node_message::Payload {
                self.payload_by(stream, tokio::time::Instant::now() + WAIT)
                    .await
            }

            async fn payload_by(
                &mut self,
                stream: u64,
                deadline: tokio::time::Instant,
            ) -> node_message::Payload {
                loop {
                    let wire = tokio::time::timeout_at(deadline, self.wire.recv())
                        .await
                        .expect("a payload on this stream in time")
                        .expect("the server is alive");
                    if let Wire::Message(n, message) = wire
                        && n == stream
                    {
                        return message.payload.expect("a payload");
                    }
                }
            }

            pub async fn hello(&mut self, stream: u64) -> proto::Hello {
                match self.payload(stream).await {
                    node_message::Payload::Hello(hello) => hello,
                    other => panic!("expected Hello first, got {other:?}"),
                }
            }

            pub async fn heartbeat(&mut self, stream: u64) -> u64 {
                loop {
                    if let node_message::Payload::Heartbeat(beat) = self.payload(stream).await {
                        return beat.sequence;
                    }
                }
            }

            pub async fn apply_result(&mut self, stream: u64) -> proto::ApplyResult {
                // Heartbeats keep arriving: the deadline is for the result.
                let deadline = tokio::time::Instant::now() + WAIT;
                loop {
                    if let node_message::Payload::ApplyResult(result) =
                        self.payload_by(stream, deadline).await
                    {
                        return result;
                    }
                }
            }

            pub async fn credential_result(&mut self, stream: u64) -> proto::CredentialApplyResult {
                let deadline = tokio::time::Instant::now() + WAIT;
                loop {
                    if let node_message::Payload::CredentialResult(result) =
                        self.payload_by(stream, deadline).await
                    {
                        return result;
                    }
                }
            }

            /// True when `stream` carries nothing but heartbeats for `period`.
            pub async fn quiet_for(&mut self, stream: u64, period: Duration) -> bool {
                let deadline = tokio::time::Instant::now() + period;
                loop {
                    match tokio::time::timeout_at(deadline, self.wire.recv()).await {
                        Err(_) => return true,
                        Ok(Some(Wire::Message(n, message))) if n == stream => {
                            if !matches!(message.payload, Some(node_message::Payload::Heartbeat(_)))
                            {
                                return false;
                            }
                        }
                        Ok(Some(_)) => {}
                        Ok(None) => return false,
                    }
                }
            }
        }

        fn frame(message: &proto::ControlMessage) -> Bytes {
            let mut buf = BytesMut::new();
            buf.put_u8(0);
            buf.put_u32(message.encoded_len() as u32);
            message.encode(&mut buf).unwrap();
            buf.freeze()
        }

        fn status_headers(code: i32, message: &str) -> http::HeaderMap {
            let mut headers = http::HeaderMap::new();
            headers.insert("grpc-status", code.to_string().parse().unwrap());
            headers.insert("grpc-message", message.parse().unwrap());
            headers
        }

        #[allow(clippy::too_many_arguments)]
        async fn rpc(
            n: u64,
            serial: String,
            request: http::Request<h2::RecvStream>,
            mut respond: h2::server::SendResponse<Bytes>,
            wire: mpsc::UnboundedSender<Wire>,
            current: Current,
            refusal: Refusal,
            delay: Duration,
        ) {
            let mut response = http::Response::builder()
                .status(200)
                .header("content-type", "application/grpc")
                .body(())
                .unwrap();
            if let Some((code, message)) = refusal.lock().unwrap().take() {
                response.headers_mut().extend(status_headers(code, message));
                let _ = respond.send_response(response, true);
                return;
            }
            let (out_tx, mut out_rx) = mpsc::unbounded_channel();
            *current.lock().unwrap() = Some(out_tx);
            let _ = wire.send(Wire::Opened(n, serial));
            tokio::time::sleep(delay).await;
            let Ok(mut send) = respond.send_response(response, false) else {
                return;
            };
            let mut body = request.into_body();
            let mut buf = BytesMut::new();
            loop {
                tokio::select! {
                    chunk = body.data() => match chunk {
                        Some(Ok(chunk)) => {
                            let _ = body.flow_control().release_capacity(chunk.len());
                            buf.extend_from_slice(&chunk);
                            while buf.len() >= 5 {
                                let len = u32::from_be_bytes(buf[1..5].try_into().unwrap()) as usize;
                                if buf.len() < 5 + len {
                                    break;
                                }
                                buf.advance(5);
                                let message = proto::NodeMessage::decode(buf.split_to(len).freeze()).unwrap();
                                let _ = wire.send(Wire::Message(n, Box::new(message)));
                            }
                        }
                        _ => break,
                    },
                    out = out_rx.recv() => match out {
                        Some(Out::Send(message)) => {
                            if send.send_data(frame(&message), false).is_err() {
                                break;
                            }
                        }
                        Some(Out::Close(code, message)) => {
                            let _ = send.send_trailers(status_headers(code, message));
                            break;
                        }
                        None => break,
                    },
                }
            }
        }
    }
}
