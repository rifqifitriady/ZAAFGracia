//! The admin Unix socket (spec §3.1): `GET /health/live`, `GET /health/ready`,
//! `GET /v1/status`, `POST /v1/reload`, `POST /v1/cache/flush`. In managed mode
//! (C2) it serves from startup, before any snapshot, and reload is refused with
//! `MANAGED_MODE`; the cache flush changes no configuration and still works.
//! A minimal HTTP/1.1 server on its own threads (not a Pingora service: Pingora's UDS bind deletes whatever file
//! the path names). Access control is the socket file's permissions: mode
//! 0660, the process group.

use std::io::{ErrorKind, Read, Write};
use std::net::Shutdown;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

use gateway_config::Problem;
use gateway_distribution::ManagedStatus;
use gateway_runtime::python_plugin::client::ServerStatus;
use gateway_runtime::{
    FlushOutcome, ReloadOutcome, Reloader, Trigger, cache_status, emit_lifecycle, flush_cache,
};
use serde_json::{Value, json};

pub const ADMIN_UNAVAILABLE: &str = "ADMIN_UNAVAILABLE";
/// `POST /v1/reload` on a managed node: the control plane owns the config.
pub const MANAGED_MODE: &str = "MANAGED_MODE";
const POINTER: &str = "/spec/admin/socket_path";
/// Largest request head the admin server reads.
pub const MAX_HEAD_BYTES: usize = 8 * 1024;
/// Largest body `POST /v1/cache/flush` accepts.
pub const MAX_FLUSH_BODY_BYTES: usize = 256;
/// Read and write timeout per connection; the whole request, head and the
/// body of a flush, must arrive within it.
pub const IO_TIMEOUT: Duration = Duration::from_secs(5);
/// Connections served at once; more get 503 `busy`.
pub const MAX_CONNECTIONS: usize = 8;
/// After a reply the server half-closes and drains what the client still
/// sends, for at most this long and this many bytes. Closing a socket with
/// unread data makes Linux reset the connection, which can discard the reply.
const LINGER: Duration = Duration::from_secs(1);
const LINGER_BYTES: usize = 64 * 1024;
/// The accept thread's own drain after a `busy` reply: what has already
/// arrived, at most this many bytes and this long.
const BUSY_DRAIN_BYTES: usize = 4 * 1024;
const BUSY_DRAIN: Duration = Duration::from_millis(50);

static NEXT_ID: AtomicU64 = AtomicU64::new(1);

/// The bound admin socket. The file is removed when this drops.
pub struct AdminSocket {
    listener: UnixListener,
    path: PathBuf,
}

impl Drop for AdminSocket {
    fn drop(&mut self) {
        let is_socket = std::fs::symlink_metadata(&self.path)
            .map(|m| m.file_type().is_socket())
            .unwrap_or(false);
        if is_socket {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

fn unavailable(message: impl Into<String>) -> Problem {
    Problem::new(ADMIN_UNAVAILABLE, POINTER, message)
}

/// Binds the admin socket: the directory must exist and not be writable by
/// every user; a stale socket file is replaced; a live socket or any other
/// file is refused. Binds inside a private 0700 directory, sets mode 0660,
/// then renames the socket into place, so it is never reachable by other
/// users with wider permissions.
pub fn bind(path: &Path) -> Result<AdminSocket, Problem> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    match std::fs::metadata(parent) {
        Ok(meta) if meta.is_dir() => {
            if meta.mode() & 0o002 != 0 {
                return Err(unavailable(
                    "the admin socket's directory must not be writable by every user",
                ));
            }
        }
        _ => return Err(unavailable("the admin socket's directory does not exist")),
    }
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_socket() => match UnixStream::connect(path) {
            Ok(_) => return Err(unavailable("another process is serving this admin socket")),
            Err(e) if e.kind() == ErrorKind::ConnectionRefused => std::fs::remove_file(path)
                .map_err(|e| {
                    unavailable(format!("cannot replace a stale admin socket: {}", e.kind()))
                })?,
            Err(e) => {
                return Err(unavailable(format!(
                    "cannot check the admin socket: {}",
                    e.kind()
                )));
            }
        },
        Ok(_) => {
            return Err(unavailable(
                "the admin socket path exists and is not a socket",
            ));
        }
        Err(e) if e.kind() == ErrorKind::NotFound => {}
        Err(e) => {
            return Err(unavailable(format!(
                "cannot check the admin socket: {}",
                e.kind()
            )));
        }
    }
    // Bind inside a fresh 0700 directory next to the target, so nobody else
    // can reach the socket while its mode still follows the umask (0777 &
    // !umask); then chmod 0660 and rename it out. The directory's mode is
    // fixed at creation and the umask can only clear bits of it.
    let staging = parent.join(format!(".gatewayd-admin.{}", std::process::id()));
    if std::fs::symlink_metadata(&staging).is_ok() {
        // Left behind by an earlier process with this pid that died mid-bind.
        let _ = std::fs::remove_dir_all(&staging);
    }
    std::fs::DirBuilder::new()
        .mode(0o700)
        .create(&staging)
        .map_err(|e| unavailable(format!("cannot bind the admin socket: {}", e.kind())))?;
    let temporary = staging.join("socket");
    let bound = UnixListener::bind(&temporary).and_then(|listener| {
        std::fs::set_permissions(&temporary, std::fs::Permissions::from_mode(0o660))?;
        std::fs::rename(&temporary, path)?;
        Ok(listener)
    });
    let _ = std::fs::remove_file(&temporary);
    let _ = std::fs::remove_dir(&staging);
    let listener =
        bound.map_err(|e| unavailable(format!("cannot bind the admin socket: {}", e.kind())))?;
    Ok(AdminSocket {
        listener,
        path: path.to_path_buf(),
    })
}

/// What the admin endpoints read.
pub struct AdminState {
    /// Set once the first generation serves (at startup in standalone mode,
    /// with the first snapshot in managed mode).
    pub reloader: OnceLock<Arc<Reloader>>,
    pub ready: Arc<AtomicBool>,
    pub shutting_down: Arc<AtomicBool>,
    /// `[{ "id", "address" }]` of the listeners, set with the reloader.
    pub listeners: OnceLock<Value>,
    /// Names of the enforced capabilities.
    pub capabilities: Vec<&'static str>,
    /// `Some` in managed mode.
    pub managed: Option<Arc<ManagedStatus>>,
}

impl AdminState {
    pub fn new(capabilities: Vec<&'static str>, managed: Option<Arc<ManagedStatus>>) -> Self {
        Self {
            reloader: OnceLock::new(),
            ready: Arc::new(AtomicBool::new(false)),
            shutting_down: Arc::new(AtomicBool::new(false)),
            listeners: OnceLock::new(),
            capabilities,
            managed,
        }
    }
}

/// The running admin server; dropping it removes the socket file.
pub struct AdminServer {
    _socket: AdminSocket,
}

/// Starts the accept thread (`admin`). Each connection is served on its own
/// thread (`admin-conn`), at most `MAX_CONNECTIONS` at once.
pub fn serve(socket: AdminSocket, state: Arc<AdminState>) -> std::io::Result<AdminServer> {
    let listener = socket.listener.try_clone()?;
    std::thread::Builder::new()
        .name("admin".into())
        .spawn(move || accept_loop(listener, state))?;
    Ok(AdminServer { _socket: socket })
}

/// Holds one of the `MAX_CONNECTIONS` slots until dropped (also on panic).
struct Slot(Arc<AtomicUsize>);

impl Drop for Slot {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

fn accept_loop(listener: UnixListener, state: Arc<AdminState>) {
    let active = Arc::new(AtomicUsize::new(0));
    loop {
        let mut stream = match listener.accept() {
            Ok((stream, _)) => stream,
            Err(_) => {
                // EMFILE and friends: back off instead of spinning.
                std::thread::sleep(Duration::from_millis(100));
                continue;
            }
        };
        let _ = stream.set_write_timeout(Some(IO_TIMEOUT));
        if active.fetch_add(1, Ordering::SeqCst) >= MAX_CONNECTIONS {
            active.fetch_sub(1, Ordering::SeqCst);
            // Never wait on the client from the accept thread: write the
            // reply, half-close and drain only what has already arrived.
            let _ =
                stream.write_all(&problem(503, "busy", "too many admin connections", &[]).bytes());
            let _ = stream.shutdown(Shutdown::Write);
            if stream.set_nonblocking(true).is_ok() {
                // Bounded by bytes and time: a client that keeps streaming
                // must not hold the accept thread.
                let mut sink = [0u8; 1024];
                let mut drained = 0;
                let until = Instant::now() + BUSY_DRAIN;
                while drained < BUSY_DRAIN_BYTES && Instant::now() < until {
                    match stream.read(&mut sink) {
                        Ok(n) if n > 0 => drained += n,
                        _ => break,
                    }
                }
            }
            continue;
        }
        let slot = Slot(Arc::clone(&active));
        let state = Arc::clone(&state);
        let spawned = std::thread::Builder::new()
            .name("admin-conn".into())
            .spawn(move || {
                let _slot = slot;
                handle(stream, &state);
            });
        // A failed spawn drops the closure, and with it the slot.
        drop(spawned);
    }
}

struct Request {
    method: String,
    path: String,
    body: Vec<u8>,
}

enum Head {
    /// The request, the length of its head and the length of its body as
    /// declared (the body itself is read afterwards).
    Complete {
        request: Request,
        head_len: usize,
        body_len: usize,
    },
    Partial,
    Reject(u16, &'static str),
}

fn parse_head(bytes: &[u8]) -> Head {
    let mut headers = [httparse::EMPTY_HEADER; 32];
    let mut request = httparse::Request::new(&mut headers);
    match request.parse(bytes) {
        Ok(httparse::Status::Complete(head_len)) => {
            let path = request.path.unwrap_or("");
            if request
                .headers
                .iter()
                .any(|h| h.name.eq_ignore_ascii_case("transfer-encoding"))
            {
                return Head::Reject(400, "body_not_allowed");
            }
            // One length: every Content-Length header must be a run of digits
            // and they must all agree.
            let mut declared: Option<usize> = None;
            for header in request
                .headers
                .iter()
                .filter(|h| h.name.eq_ignore_ascii_case("content-length"))
            {
                let length = (!header.value.is_empty()
                    && header.value.iter().all(u8::is_ascii_digit))
                .then(|| {
                    std::str::from_utf8(header.value)
                        .ok()?
                        .parse::<usize>()
                        .ok()
                })
                .flatten();
                match (length, declared) {
                    (None, _) => return Head::Reject(400, "bad_request"),
                    (Some(n), Some(previous)) if n != previous => {
                        return Head::Reject(400, "bad_request");
                    }
                    (Some(n), _) => declared = Some(n),
                }
            }
            let body_len = declared.unwrap_or(0);
            if body_len > 0 {
                // Only the flush endpoint takes a body, and a small one.
                if path != "/v1/cache/flush" {
                    return Head::Reject(400, "body_not_allowed");
                }
                if body_len > MAX_FLUSH_BODY_BYTES {
                    return Head::Reject(413, "body_too_large");
                }
            }
            Head::Complete {
                request: Request {
                    method: request.method.unwrap_or("").to_string(),
                    path: path.to_string(),
                    body: Vec::new(),
                },
                head_len,
                body_len,
            }
        }
        Ok(httparse::Status::Partial) => Head::Partial,
        Err(_) => Head::Reject(400, "bad_request"),
    }
}

/// Reads one request: the head, then the body it declares (only a flush has
/// one). All of it must arrive within `IO_TIMEOUT` of `started`; a client that
/// trickles bytes does not extend it. `None` when the client went away, closed
/// early or ran out of time.
fn read_head(stream: &mut UnixStream, started: Instant) -> Option<Result<Request, Response>> {
    let mut buffer = vec![0u8; MAX_HEAD_BYTES];
    let mut length = 0;
    loop {
        if length == buffer.len() {
            return Some(Err(problem(
                431,
                "head_too_large",
                "the request head is too large",
                &[],
            )));
        }
        let remaining = IO_TIMEOUT.checked_sub(started.elapsed())?;
        stream
            .set_read_timeout(Some(remaining.max(Duration::from_millis(1))))
            .ok()?;
        let read = stream.read(&mut buffer[length..]).ok()?;
        if read == 0 {
            return None;
        }
        length += read;
        match parse_head(&buffer[..length]) {
            Head::Complete {
                mut request,
                head_len,
                body_len,
            } => {
                // The body, if any, may have arrived with the head; read the
                // rest within the same overall time.
                let mut body = buffer[head_len..length].to_vec();
                while body.len() < body_len {
                    let remaining = IO_TIMEOUT.checked_sub(started.elapsed())?;
                    stream
                        .set_read_timeout(Some(remaining.max(Duration::from_millis(1))))
                        .ok()?;
                    let mut chunk = [0u8; MAX_FLUSH_BODY_BYTES];
                    let read = stream.read(&mut chunk).ok()?;
                    if read == 0 {
                        return None;
                    }
                    body.extend_from_slice(&chunk[..read]);
                }
                body.truncate(body_len);
                request.body = body;
                return Some(Ok(request));
            }
            Head::Partial => continue,
            Head::Reject(status, code) => {
                return Some(Err(problem(
                    status,
                    code,
                    "the request is not acceptable",
                    &[],
                )));
            }
        }
    }
}

fn handle(mut stream: UnixStream, state: &AdminState) {
    let started = Instant::now();
    let response = match read_head(&mut stream, started) {
        None => return,
        Some(Err(response)) => response,
        Some(Ok(request)) => route(&request, state),
    };
    // Only the first request of a connection is answered: Connection: close.
    if stream.write_all(&response.bytes()).is_ok() {
        linger(&mut stream);
    }
}

/// Half-closes the write side, then drains the read side (bounded in time and
/// bytes) so closing does not reset the connection under the reply.
fn linger(stream: &mut UnixStream) {
    let _ = stream.shutdown(Shutdown::Write);
    let started = Instant::now();
    let mut drained = 0;
    let mut sink = [0u8; 4096];
    while drained < LINGER_BYTES {
        let Some(remaining) = LINGER.checked_sub(started.elapsed()) else {
            return;
        };
        if stream
            .set_read_timeout(Some(remaining.max(Duration::from_millis(1))))
            .is_err()
        {
            return;
        }
        match stream.read(&mut sink) {
            Ok(0) | Err(_) => return,
            Ok(n) => drained += n,
        }
    }
}

/// The method each known path accepts.
fn allowed(path: &str) -> Option<&'static str> {
    match path {
        "/health/live" | "/health/ready" | "/v1/status" => Some("GET"),
        "/v1/reload" | "/v1/cache/flush" => Some("POST"),
        _ => None,
    }
}

fn route(request: &Request, state: &AdminState) -> Response {
    match allowed(&request.path) {
        None => problem(404, "not_found", "no such admin endpoint", &[]),
        Some(method) if method != request.method => {
            let mut response = problem(405, "method_not_allowed", "method not allowed here", &[]);
            response.allow = Some(method);
            response
        }
        Some(_) => match request.path.as_str() {
            "/health/live" | "/health/ready" => {
                let (status, body) = health(state, &request.path).unwrap_or_default();
                Response::json(status, body)
            }
            "/v1/status" => Response::json(200, status(state)),
            "/v1/cache/flush" => cache_flush(request, state),
            "/v1/reload" => reload(state),
            _ => problem(404, "not_found", "no such admin endpoint", &[]),
        },
    }
}

/// Closed set of reasons, in this order: `no_snapshot` or
/// `listeners_not_accepting`, `snapshot_stale` (a managed set's staleness
/// limit passed, C3 spec §10.7), `shutting_down`.
fn reasons(state: &AdminState) -> Vec<&'static str> {
    let mut reasons = Vec::new();
    if state.reloader.get().is_none() {
        reasons.push("no_snapshot");
    } else if !state.ready.load(Ordering::SeqCst) {
        reasons.push("listeners_not_accepting");
    }
    let stale = state
        .managed
        .as_ref()
        .and_then(|m| m.staleness())
        .is_some_and(|s| s.is_stale());
    if stale {
        reasons.push("snapshot_stale");
    }
    if state.shutting_down.load(Ordering::SeqCst) {
        reasons.push("shutting_down");
    }
    reasons
}

/// `GET /health/ready` and `GET /health/live`: status and body, shared by
/// the admin socket and the readiness endpoint (C3 spec §10.7); `None` for
/// any other path.
pub fn health(state: &AdminState, path: &str) -> Option<(u16, Value)> {
    match path {
        "/health/live" => Some((200, json!({ "live": true }))),
        "/health/ready" => {
            let reasons = reasons(state);
            Some(if reasons.is_empty() {
                (200, json!({ "ready": true }))
            } else {
                (503, json!({ "ready": false, "reasons": reasons }))
            })
        }
        _ => None,
    }
}

fn status(state: &AdminState) -> Value {
    let shutting_down = state.shutting_down.load(Ordering::SeqCst);
    let mut body = json!({
        "version": env!("CARGO_PKG_VERSION"),
        "generation": 0,
        "config_sha256": null,
        "activated_at_ms": null,
        "ready": false,
        "shutting_down": shutting_down,
        "listeners": state.listeners.get().cloned().unwrap_or_else(|| json!([])),
        "retained_generations": [],
        "last_reload": null,
        "capabilities": state.capabilities,
        "upstream_health": [],
        "python_plugins": [],
        "credentials": [],
        "cache": null,
        "managed": state.managed.as_ref().map(|m| m.to_json()),
    });
    if let Some(reloader) = state.reloader.get() {
        let active = reloader.active();
        let retained: Vec<Value> = reloader
            .tracker()
            .retained()
            .iter()
            .map(|r| json!({ "generation": r.generation, "pinned": r.pinned, "draining": r.draining }))
            .collect();
        let last = reloader.last().map(|r| {
            json!({
                "at_ms": r.at_ms,
                "trigger": r.trigger.as_str(),
                "result": r.result,
                "problems": r.problems,
            })
        });
        // Active generation only; counts, never addresses (E3 §7).
        let upstream_health: Vec<Value> = reloader
            .tracker()
            .active_snapshot()
            .health()
            .status(Instant::now())
            .into_iter()
            .map(|(backend, s)| {
                json!({
                    "backend": backend,
                    "endpoints": s.endpoints,
                    "healthy": s.healthy,
                    "half_open": s.half_open,
                    "ejected": s.ejected,
                    "excluded": s.excluded,
                })
            })
            .collect();
        // Active generation only; servers and states, never socket paths (spec §7).
        let python_plugins: Vec<Value> = reloader
            .tracker()
            .active_snapshot()
            .python()
            .map(|set| python_plugins_json(&set.status()))
            .unwrap_or_default();
        body["generation"] = json!(active.generation);
        body["config_sha256"] = json!(active.config_sha256);
        body["activated_at_ms"] = json!(active.activated_at_ms);
        body["ready"] = json!(reasons(state).is_empty());
        body["retained_generations"] = json!(retained);
        body["last_reload"] = json!(last);
        body["upstream_health"] = json!(upstream_health);
        body["python_plugins"] = json!(python_plugins);
        // Per key set the active generation declares: state, generation,
        // entries and age. Counts and times only, never a value of a set.
        body["credentials"] = json!(credentials_json(
            &reloader.tracker().active_snapshot(),
            Instant::now()
        ));
        body["cache"] = cache_status(&reloader.tracker().active_snapshot())
            .map_or(Value::Null, |s| s.to_json());
    }
    body
}

/// The `/v1/status` entry of each key set the active generation declares.
/// Names, states, counts and times only: nothing of a set's content.
fn credentials_json(snapshot: &gateway_runtime::Snapshot, now: Instant) -> Vec<Value> {
    snapshot
        .policies()
        .credential_status(now)
        .into_iter()
        .map(|c| {
            json!({
                "key_set": c.key_set,
                "state": c.state,
                "epoch": c.epoch,
                "generation": c.generation,
                "entries": c.entries,
                "age_seconds": c.age_seconds,
                "stale_accepts": c.stale_accepts,
                "answered": {
                    "full_ack": c.answered[0],
                    "full_nack": c.answered[1],
                    "delta_ack": c.answered[2],
                    "delta_nack": c.answered[3],
                },
            })
        })
        .collect()
}

/// The `/v1/status` entry of each plugin server. Only the documented fields
/// are copied: `ServerStatus` also carries what the metrics read (`up`,
/// `circuit_opens`, `reconnects`), and it has no socket path to leak.
fn python_plugins_json(servers: &[ServerStatus]) -> Vec<Value> {
    servers
        .iter()
        .map(|s| {
            json!({
                "id": s.id,
                "state": s.state,
                "circuit": s.circuit.as_str(),
                "in_flight": s.in_flight,
                "queue_depth": s.queue_depth,
                "last_error_code": s.last_error_code,
                "connected_at_ms": s.connected_at_ms,
            })
        })
        .collect()
}

/// `POST /v1/cache/flush` with `{}` or `{"route_id": "..."}`. It changes no
/// configuration, so it is allowed on a managed node. Every flush that takes
/// effect writes one `cache_flushed` event, a flush of nothing included; an
/// unknown route changes nothing and writes none. Before the first snapshot
/// (a managed node that has not received one) there is nothing to flush and
/// the answer is 503 `not_ready`, as for a reload.
fn cache_flush(request: &Request, state: &AdminState) -> Response {
    let Some(reloader) = state.reloader.get() else {
        return problem(503, "not_ready", "the gateway is still starting", &[]);
    };
    let route_id = if request.body.is_empty() {
        None
    } else {
        match serde_json::from_slice::<Value>(&request.body) {
            Ok(Value::Object(map)) if map.keys().all(|k| k == "route_id") => {
                match map.get("route_id") {
                    None => None,
                    Some(Value::String(id)) => Some(id.clone()),
                    Some(_) => {
                        return problem(400, "bad_request", "route_id must be a string", &[]);
                    }
                }
            }
            _ => {
                return problem(
                    400,
                    "bad_request",
                    "the body must be an object with at most a route_id",
                    &[],
                );
            }
        }
    };
    let snapshot = reloader.tracker().active_snapshot();
    let (entries, bytes) = match flush_cache(&snapshot, route_id.as_deref()) {
        FlushOutcome::UnknownRoute => {
            return problem(
                404,
                "unknown_route",
                "no route of the active configuration uses the response cache under this id",
                &[],
            );
        }
        // Nothing caches: a flush that removed nothing, still on record.
        FlushOutcome::NoCache => (0, 0),
        FlushOutcome::Flushed { entries, bytes } => (entries, bytes),
    };
    emit_lifecycle(
        "cache_flushed",
        json!({
            "scope": if route_id.is_some() { "route" } else { "store" },
            "route_id": route_id,
            "entries": entries,
            "bytes": bytes,
        }),
    );
    Response::json(
        200,
        json!({ "flushed_entries": entries, "flushed_bytes": bytes, "route_id": route_id }),
    )
}

fn reload(state: &AdminState) -> Response {
    if state.managed.is_some() {
        return problem(
            409,
            MANAGED_MODE,
            "this node is managed: its configuration comes from the control plane",
            &[],
        );
    }
    let Some(reloader) = state.reloader.get() else {
        return problem(503, "not_ready", "the gateway is still starting", &[]);
    };
    match reloader.reload(Trigger::Admin, false) {
        ReloadOutcome::Applied {
            generation,
            previous,
            changed,
            warnings,
        } => Response::json(
            200,
            json!({ "generation": generation, "previous": previous, "changed": changed, "warnings": warnings }),
        ),
        ReloadOutcome::Invalid(problems) => problem(
            422,
            "CONFIG_INVALID",
            "the configuration was not applied",
            &problems,
        ),
        ReloadOutcome::RestartRequired(problems) => problem(
            409,
            "RESTART_REQUIRED",
            "these changes need a restart",
            &problems,
        ),
        ReloadOutcome::Busy => problem(409, "reload_in_progress", "another reload is running", &[]),
        ReloadOutcome::NotReady => problem(503, "not_ready", "the gateway is still starting", &[]),
        ReloadOutcome::ShuttingDown => {
            problem(503, "shutting_down", "the gateway is shutting down", &[])
        }
        ReloadOutcome::Timeout => problem(
            504,
            "prepare_timeout",
            "preparing the configuration took too long",
            &[],
        ),
        ReloadOutcome::Internal => problem(500, "internal", "the reload failed unexpectedly", &[]),
    }
}

struct Response {
    status: u16,
    content_type: &'static str,
    body: Vec<u8>,
    allow: Option<&'static str>,
}

impl Response {
    fn json(status: u16, body: Value) -> Self {
        Self {
            status,
            content_type: "application/json",
            body: body.to_string().into_bytes(),
            allow: None,
        }
    }

    fn bytes(&self) -> Vec<u8> {
        let mut head = format!(
            "HTTP/1.1 {} {}\r\ncontent-type: {}\r\ncontent-length: {}\r\ncache-control: no-store\r\nconnection: close\r\n",
            self.status,
            reason(self.status),
            self.content_type,
            self.body.len()
        );
        if let Some(allow) = self.allow {
            head.push_str(&format!("allow: {allow}\r\n"));
        }
        head.push_str("\r\n");
        let mut bytes = head.into_bytes();
        bytes.extend_from_slice(&self.body);
        bytes
    }
}

fn problem(status: u16, code: &str, title: &str, errors: &[Problem]) -> Response {
    let body = json!({
        "type": "about:blank",
        "title": title,
        "status": status,
        "code": code,
        "request_id": format!("admin-{}", NEXT_ID.fetch_add(1, Ordering::SeqCst)),
        "errors": errors,
    });
    Response {
        content_type: "application/problem+json",
        ..Response::json(status, body)
    }
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        400 => "Bad Request",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        413 => "Content Too Large",
        422 => "Unprocessable Content",
        431 => "Request Header Fields Too Large",
        500 => "Internal Server Error",
        503 => "Service Unavailable",
        504 => "Gateway Timeout",
        _ => "Status",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn every_status_the_admin_socket_sends_has_its_own_reason_phrase() {
        for status in [200, 400, 404, 405, 409, 413, 422, 431, 500, 503, 504] {
            assert_ne!(reason(status), "Status", "{status}");
        }
        assert_eq!(reason(413), "Content Too Large");
    }

    use std::os::unix::net::UnixStream;

    fn private_dir() -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "zaaf-admin-test-{}-{}",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::SeqCst)
        ));
        std::fs::create_dir(&dir).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
        dir
    }

    #[test]
    fn binds_with_mode_0660_and_refuses_a_live_socket() {
        let dir = private_dir();
        let path = dir.join("admin.sock");
        let socket = bind(&path).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o660);
        let problem = bind(&path).err().unwrap();
        assert_eq!(
            (problem.code, problem.pointer.as_str()),
            (ADMIN_UNAVAILABLE, POINTER)
        );
        drop(socket);
        assert!(!path.exists(), "the socket file is removed on drop");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn binding_leaves_no_staging_directory_behind() {
        let dir = private_dir();
        let path = dir.join("admin.sock");
        let socket = bind(&path).unwrap();
        let names: Vec<_> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        assert_eq!(names, vec![std::ffi::OsString::from("admin.sock")]);
        drop(socket);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_stale_socket_is_replaced() {
        let dir = private_dir();
        let path = dir.join("admin.sock");
        // A socket file nobody listens on.
        drop(std::os::unix::net::UnixListener::bind(&path).unwrap());
        assert!(path.exists());
        let socket = bind(&path).unwrap();
        assert!(UnixStream::connect(&path).is_ok());
        drop(socket);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn refuses_a_regular_file_and_a_world_writable_directory() {
        let dir = private_dir();
        let file = dir.join("admin.sock");
        std::fs::write(&file, b"keep me").unwrap();
        assert_eq!(bind(&file).err().unwrap().code, ADMIN_UNAVAILABLE);
        assert_eq!(std::fs::read(&file).unwrap(), b"keep me", "never deleted");
        let open = dir.join("open");
        std::fs::create_dir(&open).unwrap();
        std::fs::set_permissions(&open, std::fs::Permissions::from_mode(0o777)).unwrap();
        let problem = bind(&open.join("admin.sock")).err().unwrap();
        assert!(!problem.message.contains("open"), "no path in messages");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn parses_heads_and_rejects_bodies_oversize_heads_and_garbage() {
        let parse = |bytes: &[u8]| parse_head(bytes);
        assert!(
            matches!(parse(b"GET /health/live HTTP/1.1\r\n\r\n"), Head::Complete { request: r, body_len: 0, .. } if r.method == "GET" && r.path == "/health/live")
        );
        assert!(matches!(parse(b"GET /health/li"), Head::Partial));
        assert!(matches!(
            parse(b"POST /v1/reload HTTP/1.1\r\ncontent-length: 3\r\n\r\nabc"),
            Head::Reject(400, "body_not_allowed")
        ));
        assert!(matches!(
            parse(b"POST /v1/reload HTTP/1.1\r\nContent-Length: 0\r\n\r\n"),
            Head::Complete { .. }
        ));
        assert!(matches!(
            parse(b"POST /v1/cache/flush HTTP/1.1\r\ncontent-length: 2\r\n\r\n{}"),
            Head::Complete { body_len: 2, .. }
        ));
        assert!(matches!(
            parse(b"POST /v1/cache/flush HTTP/1.1\r\ncontent-length: 257\r\n\r\n"),
            Head::Reject(413, "body_too_large")
        ));
        assert!(matches!(
            parse(b"POST /v1/cache/flush HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n"),
            Head::Reject(400, "body_not_allowed")
        ));
        assert!(matches!(
            parse(b"\x00\x01 nonsense\r\n\r\n"),
            Head::Reject(400, "bad_request")
        ));
    }

    #[test]
    fn content_length_is_one_agreed_run_of_digits() {
        let flush = |lengths: &[&str]| {
            let mut raw = b"POST /v1/cache/flush HTTP/1.1\r\n".to_vec();
            for value in lengths {
                raw.extend_from_slice(format!("content-length: {value}\r\n").as_bytes());
            }
            raw.extend_from_slice(b"\r\n");
            parse_head(&raw)
        };
        // The same value twice is one value.
        assert!(matches!(
            flush(&["2", "2"]),
            Head::Complete { body_len: 2, .. }
        ));
        assert!(matches!(flush(&["00"]), Head::Complete { body_len: 0, .. }));
        assert!(matches!(
            flush(&["0", "0"]),
            Head::Complete { body_len: 0, .. }
        ));
        for lengths in [
            &["2", "5"][..],
            &["2", "0"][..],
            &["0", "2"][..],
            &["+2"][..],
            &["-1"][..],
            &["99999999999999999999"][..],
            &["abc"][..],
            &[""][..],
            &["2 2"][..],
            &["0x2"][..],
            &["2,2"][..],
        ] {
            assert!(
                matches!(flush(lengths), Head::Reject(400, "bad_request")),
                "{lengths:?}"
            );
        }
        // Over the limit stays 413 whatever else is wrong with other paths.
        assert!(matches!(
            flush(&["257"]),
            Head::Reject(413, "body_too_large")
        ));
        // A zero length is no body on any path; a real one is refused off the flush path.
        let reload = |value: &str| {
            parse_head(
                format!("POST /v1/reload HTTP/1.1\r\ncontent-length: {value}\r\n\r\n").as_bytes(),
            )
        };
        assert!(matches!(reload("00"), Head::Complete { body_len: 0, .. }));
        assert!(matches!(reload("2"), Head::Reject(400, "body_not_allowed")));
        assert!(matches!(
            parse_head(
                b"POST /v1/reload HTTP/1.1\r\ncontent-length: 0\r\ntransfer-encoding: chunked\r\n\r\n"
            ),
            Head::Reject(400, "body_not_allowed")
        ));
    }

    #[test]
    fn routes_methods_and_unknown_paths() {
        assert_eq!(allowed("/health/live"), Some("GET"));
        assert_eq!(allowed("/v1/reload"), Some("POST"));
        assert_eq!(allowed("/nope"), None);
    }

    // ---- end-to-end tests over a real socket and a real Reloader ----

    use gateway_runtime::{
        Generation, GenerationTracker, HealthProbes, JwksRefreshers, Loaded, NoTelemetry,
        ReloaderParts, Snapshot, SnapshotStore, prepare_generation,
    };

    const MINIMAL: &str = include_str!("../../../examples/standalone/gateway-minimal.json");

    struct Rig {
        dir: PathBuf,
        socket: PathBuf,
        config: PathBuf,
        ready: Arc<AtomicBool>,
        shutting_down: Arc<AtomicBool>,
        state: Arc<AdminState>,
        _server: AdminServer,
    }

    impl Drop for Rig {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn rig() -> Rig {
        rig_with(MINIMAL)
    }

    fn rig_with(text: &str) -> Rig {
        let dir = private_dir();
        let config = dir.join("gateway.json");
        std::fs::write(&config, text).unwrap();
        let load = |path: &Path| crate::config_file::load(path).map_err(|e| e.problems);
        let first = Snapshot::prepare(load(&config).unwrap(), 1).unwrap();
        let generation = Generation::new(first);
        let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&generation.snapshot)));
        let tracker = Arc::new(GenerationTracker::new(generation));
        let ready = Arc::new(AtomicBool::new(true));
        let shutting_down = Arc::new(AtomicBool::new(false));
        let reloader = Arc::new(Reloader::new(ReloaderParts {
            path: config.clone(),
            loader: Box::new(move |path| {
                load(path).map(|config| Loaded {
                    config,
                    sha256: "abc".into(),
                })
            }),
            prepare: Box::new(prepare_generation),
            prepare_timeout: Duration::from_secs(30),
            store,
            tracker,
            telemetry: Arc::new(NoTelemetry),
            ready: Arc::clone(&ready),
            shutting_down: Arc::clone(&shutting_down),
            initial_sha256: "abc".into(),
            jwks: JwksRefreshers::start().unwrap(),
            health: HealthProbes::start(Arc::new(NoTelemetry)).unwrap(),
        }));
        let state = Arc::new(AdminState {
            reloader: OnceLock::from(reloader),
            ready: Arc::clone(&ready),
            shutting_down: Arc::clone(&shutting_down),
            listeners: OnceLock::from(json!([{ "id": "http", "address": "127.0.0.1:8080" }])),
            capabilities: vec!["jwt"],
            managed: None,
        });
        let socket = dir.join("admin.sock");
        let server = serve(bind(&socket).unwrap(), Arc::clone(&state)).unwrap();
        Rig {
            dir,
            socket,
            config,
            ready,
            shutting_down,
            state,
            _server: server,
        }
    }

    struct Reply {
        status: u16,
        head: String,
        body: Value,
    }

    impl Reply {
        fn header(&self, name: &str) -> Option<&str> {
            self.head.lines().skip(1).find_map(|line| {
                let (key, value) = line.split_once(':')?;
                key.eq_ignore_ascii_case(name).then_some(value.trim())
            })
        }
    }

    fn parse_reply(raw: &[u8]) -> Reply {
        let text = String::from_utf8(raw.to_vec()).unwrap();
        let (head, body) = text.split_once("\r\n\r\n").expect("a complete reply");
        let status = head.split(' ').nth(1).unwrap().parse().unwrap();
        Reply {
            status,
            head: head.to_string(),
            body: serde_json::from_str(body).unwrap_or(Value::Null),
        }
    }

    /// Sends `raw` and reads to EOF with a generous bound. A reset (`Err`)
    /// fails the test: the reply must survive the close.
    fn exchange(socket: &Path, raw: &[u8]) -> Reply {
        let mut stream = UnixStream::connect(socket).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(30)))
            .unwrap();
        stream.write_all(raw).unwrap();
        let mut reply = Vec::new();
        stream
            .read_to_end(&mut reply)
            .expect("the reply is read to EOF, not reset");
        parse_reply(&reply)
    }

    fn get(socket: &Path, path: &str) -> Reply {
        exchange(
            socket,
            format!("GET {path} HTTP/1.1\r\nhost: admin\r\n\r\n").as_bytes(),
        )
    }

    fn post(socket: &Path, path: &str) -> Reply {
        exchange(
            socket,
            format!("POST {path} HTTP/1.1\r\nhost: admin\r\ncontent-length: 0\r\n\r\n").as_bytes(),
        )
    }

    fn post_body(socket: &Path, path: &str, body: &str) -> Reply {
        exchange(
            socket,
            format!(
                "POST {path} HTTP/1.1\r\nhost: admin\r\ncontent-length: {}\r\n\r\n{body}",
                body.len()
            )
            .as_bytes(),
        )
    }

    #[test]
    fn health_and_status_report_the_running_gateway() {
        let rig = rig();
        let live = get(&rig.socket, "/health/live");
        assert_eq!(live.status, 200);
        assert_eq!(live.header("content-type"), Some("application/json"));
        assert_eq!(live.header("connection"), Some("close"));
        assert_eq!(live.body, json!({ "live": true }));

        let ready = get(&rig.socket, "/health/ready");
        assert_eq!((ready.status, ready.body), (200, json!({ "ready": true })));

        let status = get(&rig.socket, "/v1/status");
        assert_eq!(status.status, 200);
        assert_eq!(status.body["generation"], 1);
        assert_eq!(status.body["config_sha256"], "abc");
        assert_eq!(status.body["ready"], true);
        assert_eq!(status.body["shutting_down"], false);
        assert_eq!(status.body["listeners"][0]["id"], "http");
        assert_eq!(status.body["capabilities"], json!(["jwt"]));
        assert_eq!(status.body["retained_generations"], json!([]));
        assert_eq!(status.body["upstream_health"], json!([]));
        assert_eq!(status.body["last_reload"], Value::Null);
        assert_eq!(status.body["managed"], Value::Null);
        // No route caches, so there is no cache block.
        assert_eq!(status.body["cache"], Value::Null);
    }

    const CACHING: &str = include_str!("../../../examples/standalone/gateway-cache.json");

    #[test]
    fn status_shows_the_cache_of_the_routes_that_use_it() {
        let rig = rig_with(CACHING);
        let cache = get(&rig.socket, "/v1/status").body["cache"].clone();
        assert!(cache.is_object(), "{cache}");
        assert_eq!(cache["routes"][0]["route_id"], "echo-route");
        assert_eq!(cache["routes"][0]["policy_id"], "catalog-cache");
        for field in [
            "entries",
            "bytes",
            "max_total_bytes",
            "max_entries",
            "fill_bytes",
        ] {
            assert!(cache[field].is_u64(), "{field}: {cache}");
        }
    }

    #[test]
    fn flush_without_a_cache_is_a_noop_and_a_named_route_is_unknown() {
        let rig = rig();
        for body in ["", "{}"] {
            let reply = post_body(&rig.socket, "/v1/cache/flush", body);
            assert_eq!(reply.status, 200, "{body:?}");
            assert_eq!(
                reply.body,
                json!({ "flushed_entries": 0, "flushed_bytes": 0, "route_id": null })
            );
        }
        let reply = post_body(
            &rig.socket,
            "/v1/cache/flush",
            r#"{"route_id":"echo-route"}"#,
        );
        assert_eq!(
            (reply.status, reply.body["code"].as_str()),
            (404, Some("unknown_route"))
        );
        // Nothing changed.
        assert_eq!(get(&rig.socket, "/v1/status").body["generation"], 1);
    }

    #[test]
    fn flush_names_its_scope_and_refuses_unknown_routes_and_bad_bodies() {
        let rig = rig_with(CACHING);
        let all = post_body(&rig.socket, "/v1/cache/flush", "{}");
        assert_eq!(all.status, 200);
        assert_eq!(all.body["route_id"], Value::Null);
        assert!(all.body["flushed_entries"].is_u64() && all.body["flushed_bytes"].is_u64());
        let empty = post(&rig.socket, "/v1/cache/flush");
        assert_eq!(
            (empty.status, empty.body["route_id"].clone()),
            (200, Value::Null)
        );

        let one = post_body(
            &rig.socket,
            "/v1/cache/flush",
            r#"{"route_id":"echo-route"}"#,
        );
        assert_eq!(one.status, 200);
        assert_eq!(one.body["route_id"], "echo-route");

        let unknown = post_body(&rig.socket, "/v1/cache/flush", r#"{"route_id":"nope"}"#);
        assert_eq!(
            (unknown.status, unknown.body["code"].as_str()),
            (404, Some("unknown_route"))
        );

        for body in [
            "[]",
            "[1]",
            "null",
            "\"x\"",
            "not json",
            r#"{"route_id":3}"#,
            r#"{"route_id":null}"#,
            r#"{"route_id":"echo-route","extra":1}"#,
            r#"{"other":1}"#,
        ] {
            let reply = post_body(&rig.socket, "/v1/cache/flush", body);
            assert_eq!(reply.status, 400, "{body}");
            assert_eq!(reply.body["code"], "bad_request", "{body}");
        }

        // 256 bytes are taken, 257 are not; the oversize body is never read.
        let pad = "x".repeat(MAX_FLUSH_BODY_BYTES - r#"{"route_id":""}"#.len());
        let at_limit = post_body(
            &rig.socket,
            "/v1/cache/flush",
            &format!(r#"{{"route_id":"{pad}"}}"#),
        );
        assert_eq!(at_limit.status, 404);
        let over = post_body(
            &rig.socket,
            "/v1/cache/flush",
            &format!(r#"{{"route_id":"{pad}x"}}"#),
        );
        assert_eq!(
            (over.status, over.body["code"].as_str()),
            (413, Some("body_too_large"))
        );
    }

    #[test]
    fn flush_reads_a_body_that_arrives_after_the_head() {
        let rig = rig_with(CACHING);
        let mut stream = UnixStream::connect(&rig.socket).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(30)))
            .unwrap();
        stream
            .write_all(
                b"POST /v1/cache/flush HTTP/1.1\r\nhost: admin\r\ncontent-length: 25\r\n\r\n",
            )
            .unwrap();
        std::thread::sleep(Duration::from_millis(100));
        stream.write_all(br#"{"route_id":"echo-route"}"#).unwrap();
        let mut reply = Vec::new();
        stream.read_to_end(&mut reply).unwrap();
        let reply = parse_reply(&reply);
        assert_eq!(
            (reply.status, reply.body["route_id"].as_str()),
            (200, Some("echo-route"))
        );
    }

    /// Sends a flush head that declares 25 bytes and only 5 of them; returns
    /// what the server answered before it closed, and how long that took.
    fn flush_with_a_short_body(close_early: bool) -> (Vec<u8>, Duration) {
        let rig = rig_with(CACHING);
        let mut stream = UnixStream::connect(&rig.socket).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(30)))
            .unwrap();
        let started = Instant::now();
        stream
            .write_all(
                b"POST /v1/cache/flush HTTP/1.1\r\nhost: admin\r\ncontent-length: 25\r\n\r\n{\"rou",
            )
            .unwrap();
        if close_early {
            stream.shutdown(std::net::Shutdown::Write).unwrap();
        }
        let mut reply = Vec::new();
        let _ = stream.read_to_end(&mut reply);
        let took = started.elapsed();
        // Nothing was flushed and the gateway still answers.
        assert_eq!(get(&rig.socket, "/v1/status").body["generation"], 1);
        (reply, took)
    }

    #[test]
    fn a_flush_body_shorter_than_declared_ends_the_connection_without_a_reply() {
        let (reply, took) = flush_with_a_short_body(true);
        assert!(reply.is_empty(), "{}", String::from_utf8_lossy(&reply));
        assert!(took < IO_TIMEOUT, "{took:?}");
    }

    #[test]
    fn a_flush_body_that_stalls_is_cut_off_at_the_deadline() {
        let (reply, took) = flush_with_a_short_body(false);
        assert!(reply.is_empty(), "{}", String::from_utf8_lossy(&reply));
        assert!(took >= IO_TIMEOUT - Duration::from_millis(500), "{took:?}");
        assert!(took < IO_TIMEOUT + Duration::from_secs(3), "{took:?}");
    }

    #[test]
    fn a_body_is_still_refused_everywhere_but_the_flush_path() {
        let rig = rig();
        for path in ["/v1/reload", "/health/live", "/v1/status", "/nope"] {
            let reply = post_body(&rig.socket, path, "{}");
            assert_eq!(
                (reply.status, reply.body["code"].as_str()),
                (400, Some("body_not_allowed")),
                "{path}"
            );
        }
        let reply = exchange(
            &rig.socket,
            b"POST /v1/cache/flush HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
        );
        assert_eq!(reply.body["code"], "body_not_allowed");
        let wrong = get(&rig.socket, "/v1/cache/flush");
        assert_eq!(wrong.status, 405);
        assert_eq!(wrong.header("allow"), Some("POST"));
    }

    #[test]
    fn a_managed_node_flushes_the_cache_but_still_refuses_reload() {
        let (rig, state) = managed_rig();
        let socket = rig.dir.join("managed-flush.sock");
        let _server = serve(bind(&socket).unwrap(), Arc::clone(&state)).unwrap();
        // Before the first snapshot there is nothing to flush.
        let early = post_body(&socket, "/v1/cache/flush", "{}");
        assert_eq!(
            (early.status, early.body["code"].as_str()),
            (503, Some("not_ready"))
        );
        let _ = state
            .reloader
            .set(Arc::clone(rig.state.reloader.get().unwrap()));
        let flushed = post_body(&socket, "/v1/cache/flush", "{}");
        assert_eq!(flushed.status, 200);
        assert_eq!(post(&socket, "/v1/reload").status, 409);
    }

    /// A managed node before its first snapshot: no reloader yet.
    fn managed_rig() -> (Rig, Arc<AdminState>) {
        let rig = rig();
        let state = Arc::new(AdminState::new(
            vec!["managed"],
            Some(Arc::new(ManagedStatus::new("edge-1", "https://cp:8471"))),
        ));
        (rig, state)
    }

    #[test]
    fn a_managed_node_before_its_first_snapshot_is_not_ready_and_refuses_reload() {
        let (rig, state) = managed_rig();
        let socket = rig.dir.join("managed.sock");
        let _server = serve(bind(&socket).unwrap(), Arc::clone(&state)).unwrap();
        let ready = get(&socket, "/health/ready");
        assert_eq!(
            (ready.status, ready.body),
            (503, json!({ "ready": false, "reasons": ["no_snapshot"] }))
        );
        let status = get(&socket, "/v1/status").body;
        assert_eq!(status["generation"], 0);
        assert_eq!(status["config_sha256"], Value::Null);
        assert_eq!(status["listeners"], json!([]));
        assert_eq!(status["upstream_health"], json!([]));
        assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
        assert_eq!(status["managed"]["node_id"], "edge-1");
        let reload = post(&socket, "/v1/reload");
        assert_eq!(
            (reload.status, reload.body["code"].as_str()),
            (409, Some(MANAGED_MODE))
        );
        state.shutting_down.store(true, Ordering::SeqCst);
        assert_eq!(
            get(&socket, "/health/ready").body["reasons"],
            json!(["no_snapshot", "shutting_down"])
        );
    }

    #[test]
    fn a_stale_managed_node_reports_snapshot_stale_until_a_message_arrives() {
        use gateway_distribution::clock::{Clock, TestClock};
        use gateway_distribution::staleness::Staleness;
        use gateway_distribution::status::Settings;

        let (rig, state) = managed_rig();
        let clock = TestClock::new(1_000_000);
        let staleness = Arc::new(Staleness::new(
            Arc::clone(&clock) as Arc<dyn Clock>,
            Box::new(|_| {}),
        ));
        state.managed.as_ref().unwrap().configure(
            Settings {
                cache_enabled: true,
                cache_directory: "/var/lib/gateway/managed".into(),
                wait_seconds: 15,
                health_address: None,
            },
            Arc::clone(&staleness),
        );
        let _ = state
            .reloader
            .set(Arc::clone(rig.state.reloader.get().unwrap()));
        state.ready.store(true, Ordering::SeqCst);
        staleness.contact();
        staleness.set_limit(1800);
        assert_eq!(health(&state, "/health/ready").unwrap().0, 200);
        clock.advance(Duration::from_millis(1_799_999));
        assert_eq!(health(&state, "/health/ready").unwrap().0, 200);
        clock.advance(Duration::from_millis(1));
        assert_eq!(
            health(&state, "/health/ready").unwrap(),
            (
                503,
                json!({ "ready": false, "reasons": ["snapshot_stale"] })
            )
        );
        state.shutting_down.store(true, Ordering::SeqCst);
        assert_eq!(
            health(&state, "/health/ready").unwrap().1["reasons"],
            json!(["snapshot_stale", "shutting_down"])
        );
        state.shutting_down.store(false, Ordering::SeqCst);
        staleness.contact();
        assert_eq!(health(&state, "/health/ready").unwrap().0, 200);
        assert_eq!(health(&state, "/health/live").unwrap().0, 200);
        assert_eq!(health(&state, "/v1/status"), None);
    }

    #[test]
    fn a_managed_node_reports_its_generation_once_serving() {
        let (rig, state) = managed_rig();
        let socket = rig.dir.join("serving.sock");
        let _server = serve(bind(&socket).unwrap(), Arc::clone(&state)).unwrap();
        let _ = state
            .reloader
            .set(Arc::clone(rig.state.reloader.get().unwrap()));
        assert_eq!(
            get(&socket, "/health/ready").body["reasons"],
            json!(["listeners_not_accepting"])
        );
        state.ready.store(true, Ordering::SeqCst);
        assert_eq!(get(&socket, "/health/ready").status, 200);
        assert_eq!(get(&socket, "/v1/status").body["generation"], 1);
        assert_eq!(post(&socket, "/v1/reload").status, 409);
    }

    #[test]
    fn status_lists_no_key_set_when_none_is_declared() {
        let rig = rig();
        let status = get(&rig.socket, "/v1/status");
        assert_eq!(status.body["credentials"], json!([]));
    }

    #[test]
    fn a_declared_key_set_is_listed_as_pending_with_counts_only() {
        use gateway_config::{CompileContext, compile_config, parse_config};
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["credential_sets"] = json!([{"id": "status-test-set", "kind": "api_key"}]);
        doc["spec"]["policies"] = json!([{
            "id": "key", "kind": "api_key", "credential_set": "status-test-set",
            "allow_any_authenticated": true
        }]);
        doc["spec"]["routes"][0]["policy_ids"] = json!(["key"]);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        let snapshot = gateway_runtime::Snapshot::prepare(config, 1).unwrap();
        let rows = credentials_json(&snapshot, Instant::now());
        assert_eq!(
            rows,
            [json!({
                "key_set": "status-test-set", "state": "pending", "epoch": 0, "generation": 0,
                "entries": 0, "age_seconds": null, "stale_accepts": 0,
                "answered": {"full_ack": 0, "full_nack": 0, "delta_ack": 0, "delta_nack": 0},
            })]
        );
    }

    #[test]
    fn status_lists_no_python_plugin_servers_when_none_are_configured() {
        let rig = rig();
        let status = get(&rig.socket, "/v1/status");
        assert_eq!(status.body["python_plugins"], json!([]));
    }

    #[test]
    fn the_status_of_a_plugin_server_names_only_the_documented_fields() {
        use gateway_runtime::python_plugin::circuit::State;
        let rendered = python_plugins_json(&[
            ServerStatus {
                id: "enrich".into(),
                state: "connected",
                circuit: State::HalfOpen,
                in_flight: 2,
                queue_depth: 3,
                last_error_code: Some("timeout"),
                connected_at_ms: Some(1_700_000_000_000),
                up: true,
                circuit_opens: 7,
                reconnects: 9,
            },
            ServerStatus {
                id: "other".into(),
                state: "connecting",
                circuit: State::Open,
                in_flight: 0,
                queue_depth: 0,
                last_error_code: None,
                connected_at_ms: None,
                up: false,
                circuit_opens: 0,
                reconnects: 0,
            },
        ]);
        assert_eq!(
            json!(rendered),
            json!([
                {
                    "id": "enrich", "state": "connected", "circuit": "half_open",
                    "in_flight": 2, "queue_depth": 3,
                    "last_error_code": "timeout",
                    "connected_at_ms": 1_700_000_000_000_u64
                },
                {
                    "id": "other", "state": "connecting", "circuit": "open",
                    "in_flight": 0, "queue_depth": 0,
                    "last_error_code": null, "connected_at_ms": null
                }
            ])
        );
        // The internal counters the metrics read are not part of the status.
        for entry in &rendered {
            let keys: Vec<&str> = entry
                .as_object()
                .unwrap()
                .keys()
                .map(String::as_str)
                .collect();
            assert_eq!(keys.len(), 7, "{keys:?}");
            for internal in ["up", "circuit_opens", "reconnects"] {
                assert!(!keys.contains(&internal), "{internal} leaked");
            }
        }
    }

    #[test]
    fn status_reports_upstream_health_per_backend_without_addresses() {
        let rig = rig();
        let mut doc: Value = serde_json::from_str(MINIMAL).unwrap();
        doc["spec"]["backends"][0]["health"] = json!({ "passive": {} });
        std::fs::write(&rig.config, doc.to_string()).unwrap();
        assert_eq!(post(&rig.socket, "/v1/reload").status, 200);
        let status = get(&rig.socket, "/v1/status");
        assert_eq!(
            status.body["upstream_health"],
            json!([{
                "backend": "echo", "endpoints": 1, "healthy": 1,
                "half_open": 0, "ejected": 0, "excluded": 0
            }])
        );
        assert!(
            !status.body["upstream_health"]
                .to_string()
                .contains("127.0.0.1")
        );
    }

    #[test]
    fn readiness_is_503_with_reasons_until_ready_and_while_shutting_down() {
        let rig = rig();
        rig.ready.store(false, Ordering::SeqCst);
        let starting = get(&rig.socket, "/health/ready");
        assert_eq!(starting.status, 503);
        assert_eq!(
            starting.body,
            json!({ "ready": false, "reasons": ["listeners_not_accepting"] })
        );
        rig.ready.store(true, Ordering::SeqCst);
        rig.shutting_down.store(true, Ordering::SeqCst);
        let stopping = get(&rig.socket, "/health/ready");
        assert_eq!(stopping.status, 503);
        assert_eq!(
            stopping.body,
            json!({ "ready": false, "reasons": ["shutting_down"] })
        );
        assert_eq!(get(&rig.socket, "/v1/status").body["ready"], false);
    }

    #[test]
    fn reload_applies_and_status_shows_the_retired_generation() {
        let rig = rig();
        let applied = post(&rig.socket, "/v1/reload");
        assert_eq!(applied.status, 200, "{:?}", applied.body);
        assert_eq!(applied.body["generation"], 2);
        assert_eq!(applied.body["previous"], 1);
        let status = get(&rig.socket, "/v1/status");
        assert_eq!(status.body["generation"], 2);
        assert_eq!(status.body["retained_generations"][0]["generation"], 1);
        assert_eq!(status.body["last_reload"]["trigger"], "admin");
        assert_eq!(status.body["last_reload"]["result"], "ok");
    }

    #[test]
    fn failed_reloads_are_problem_json_and_keep_the_active_generation() {
        let rig = rig();
        // Invalid: the file is no configuration.
        std::fs::write(&rig.config, b"{ not a config").unwrap();
        let invalid = post(&rig.socket, "/v1/reload");
        assert_eq!(invalid.status, 422);
        assert_eq!(
            invalid.header("content-type"),
            Some("application/problem+json")
        );
        assert_eq!(invalid.body["code"], "CONFIG_INVALID");
        assert_eq!(invalid.body["status"], 422);
        assert_eq!(invalid.body["type"], "about:blank");
        assert!(
            invalid.body["request_id"]
                .as_str()
                .unwrap()
                .starts_with("admin-")
        );
        assert!(!invalid.body["errors"].as_array().unwrap().is_empty());
        // Restart required: a listener moves.
        std::fs::write(
            &rig.config,
            MINIMAL.replace("127.0.0.1:8080", "127.0.0.1:8081"),
        )
        .unwrap();
        let restart = post(&rig.socket, "/v1/reload");
        assert_eq!(restart.status, 409);
        assert_eq!(restart.body["code"], "RESTART_REQUIRED");
        assert_eq!(restart.body["errors"][0]["code"], "RESTART_REQUIRED");
        // Not ready.
        rig.ready.store(false, Ordering::SeqCst);
        let early = post(&rig.socket, "/v1/reload");
        assert_eq!(
            (early.status, early.body["code"].as_str()),
            (503, Some("not_ready"))
        );
        rig.ready.store(true, Ordering::SeqCst);
        // Shutting down.
        rig.shutting_down.store(true, Ordering::SeqCst);
        let late = post(&rig.socket, "/v1/reload");
        assert_eq!(
            (late.status, late.body["code"].as_str()),
            (503, Some("shutting_down"))
        );
        rig.shutting_down.store(false, Ordering::SeqCst);

        let status = get(&rig.socket, "/v1/status");
        assert_eq!(status.body["generation"], 1, "nothing was published");
        assert_eq!(status.body["retained_generations"], json!([]));
    }

    #[test]
    fn unknown_paths_and_wrong_methods_are_problem_json() {
        let rig = rig();
        let missing = get(&rig.socket, "/nope");
        assert_eq!(
            (missing.status, missing.body["code"].as_str()),
            (404, Some("not_found"))
        );
        assert_eq!(
            missing.header("content-type"),
            Some("application/problem+json")
        );
        let wrong = post(&rig.socket, "/health/live");
        assert_eq!(
            (wrong.status, wrong.body["code"].as_str()),
            (405, Some("method_not_allowed"))
        );
        assert_eq!(wrong.header("allow"), Some("GET"));
        let wrong = get(&rig.socket, "/v1/reload");
        assert_eq!(wrong.status, 405);
        assert_eq!(wrong.header("allow"), Some("POST"));
        // An unknown path is unknown for any method, and never a reload.
        let unknown = post(&rig.socket, "/v1/nope");
        assert_eq!(
            (unknown.status, unknown.body["code"].as_str()),
            (404, Some("not_found"))
        );
        assert_eq!(get(&rig.socket, "/v1/status").body["generation"], 1);
    }

    #[test]
    fn a_request_with_a_body_is_refused_and_the_reply_survives_the_close() {
        let rig = rig();
        let mut raw = b"POST /v1/reload HTTP/1.1\r\ncontent-length: 5000\r\n\r\n".to_vec();
        raw.extend(std::iter::repeat_n(b'x', 5000));
        let refused = exchange(&rig.socket, &raw);
        assert_eq!(refused.status, 400);
        assert_eq!(refused.body["code"], "body_not_allowed");
        // Nothing was reloaded.
        assert_eq!(get(&rig.socket, "/v1/status").body["generation"], 1);
        let chunked = exchange(
            &rig.socket,
            b"POST /v1/reload HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n0\r\n\r\n",
        );
        assert_eq!(chunked.body["code"], "body_not_allowed");
    }

    #[test]
    fn an_oversize_head_gets_431_and_garbage_gets_400() {
        let rig = rig();
        let mut raw = b"GET /health/live HTTP/1.1\r\nx-pad: ".to_vec();
        raw.extend(std::iter::repeat_n(b'a', 3 * MAX_HEAD_BYTES));
        raw.extend_from_slice(b"\r\n\r\n");
        let big = exchange(&rig.socket, &raw);
        assert_eq!(
            (big.status, big.body["code"].as_str()),
            (431, Some("head_too_large"))
        );
        let junk = exchange(&rig.socket, b"\x00\x01 nonsense\r\n\r\n");
        assert_eq!(
            (junk.status, junk.body["code"].as_str()),
            (400, Some("bad_request"))
        );
    }

    #[test]
    fn a_client_that_trickles_its_head_is_cut_off_at_the_deadline() {
        let rig = rig();
        let mut stream = UnixStream::connect(&rig.socket).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(30)))
            .unwrap();
        let writer = stream.try_clone().unwrap();
        let started = Instant::now();
        // One byte a second never completes a head; a per-read timeout alone
        // would let this run for ever.
        let feeder = std::thread::spawn(move || {
            let mut writer = writer;
            for byte in b"GET /health/live HTTP/1.1\r\nx: aaaaaaaaaaaaaaaaaaaaaaaaaaaa" {
                if writer.write_all(&[*byte]).is_err() {
                    return;
                }
                std::thread::sleep(Duration::from_secs(1));
            }
        });
        let mut reply = Vec::new();
        let _ = stream.read_to_end(&mut reply);
        let elapsed = started.elapsed();
        assert!(reply.is_empty(), "no reply to an incomplete head");
        assert!(elapsed < Duration::from_secs(25), "closed in {elapsed:?}");
        drop(stream);
        feeder.join().unwrap();
        // The server is still fine.
        assert_eq!(get(&rig.socket, "/health/live").status, 200);
    }

    #[test]
    fn the_ninth_connection_gets_busy_and_a_slot_frees_when_clients_leave() {
        let rig = rig();
        let idle: Vec<UnixStream> = (0..MAX_CONNECTIONS)
            .map(|_| UnixStream::connect(&rig.socket).unwrap())
            .collect();
        let busy = {
            let mut stream = UnixStream::connect(&rig.socket).unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(30)))
                .unwrap();
            let mut reply = Vec::new();
            stream.read_to_end(&mut reply).unwrap();
            parse_reply(&reply)
        };
        assert_eq!(
            (busy.status, busy.body["code"].as_str()),
            (503, Some("busy"))
        );
        assert_eq!(
            busy.header("content-type"),
            Some("application/problem+json")
        );
        drop(idle);
        // The slots free as the server sees the closes; poll, do not sleep.
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            let reply = get(&rig.socket, "/health/live");
            if reply.status == 200 {
                break;
            }
            assert!(Instant::now() < deadline, "slots never freed");
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    #[test]
    fn dropping_the_server_removes_the_socket_file() {
        let rig = rig();
        let socket = rig.socket.clone();
        assert!(socket.exists());
        drop(rig);
        assert!(!socket.exists());
    }
}
