use std::cell::Cell;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use gateway_config::{CompiledConfig, CompiledListener, Problem, SecretBundle, codes};
use gateway_distribution::client;
use gateway_runtime::python_plugin::client::ServerStatus;
use gateway_runtime::{
    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, GatewayTelemetry, Generation,
    GenerationTracker, HealthProbes, JwksRefreshers, Level, Loaded, PLUGIN_UNAVAILABLE,
    PREPARE_TIMEOUT, PluginSet, PythonSet, Reloader, ReloaderParts, ServerHooks, Snapshot,
    SnapshotStore, TLS_UNAVAILABLE, build_server, emit_lifecycle, install_pingora_log,
    install_sink, prepare_generation, run_args, set_level, spawn_janitor, startup_warnings,
    unavailable_capabilities,
};
use gateway_telemetry::{Metrics, MetricsServer};
use pingora::listeners::tls::TlsSettings;
use serde_json::{Value, json};

use crate::cli::{Output, ServeArgs};
use crate::{admin, config_file, exit, output, sd_notify, sighup};

pub const LISTENER_UNAVAILABLE: &str = "LISTENER_UNAVAILABLE";
pub const METRICS_UNAVAILABLE: &str = "METRICS_UNAVAILABLE";
/// A startup thread or signal handler could not be created.
pub(crate) const SIGNAL_UNAVAILABLE: &str = "SIGNAL_UNAVAILABLE";
/// The upstream health thread or its runtime could not be created (E3).
const HEALTH_UNAVAILABLE: &str = "HEALTH_UNAVAILABLE";

/// Capabilities `/v1/status` lists as enforced (and a managed node sends in
/// `Hello`).
pub(crate) const CAPABILITIES: [&str; 25] = [
    "routing",
    "https_listeners",
    "upstream_tls",
    "streams",
    "jwt",
    "local_rate_limit",
    "lua_plugins",
    "reload",
    "metrics",
    "log_level",
    "total_deadline",
    "upstream_health",
    "managed",
    "client_ip",
    "ip_access",
    "cors",
    "route_filters",
    "managed_staleness",
    "python_plugins",
    "jwt_identity",
    "authorization",
    "response_cache",
    "client_auth",
    "client_cert",
    "jwt_profile",
];

/// Listed by a managed node only: the standalone `/v1/status` never claims
/// them. `introspection` is one: its client credentials are secret references.
pub(crate) const MANAGED_ONLY_CAPABILITIES: [&str; 6] = [
    "secret_bundle",
    "kubernetes_source",
    "credential_sets",
    "api_key",
    "client_cert_sets",
    "introspection",
];

/// The earliest expiry in each listener's client CA bundle, in Unix seconds:
/// one series per listener with `client_auth`, read from its trust cell, so a
/// reload that swaps the bundle shows at the next scrape.
fn client_ca_not_after(certs: &gateway_runtime::ListenerCerts) -> Vec<(String, f64)> {
    certs
        .trust_status()
        .into_iter()
        .filter_map(|(id, _, not_after, _)| Some((id, not_after?)))
        .collect()
}

/// Access log queue length; entries beyond it are dropped and counted.
pub(crate) const ACCESS_LOG_CAPACITY: usize = 4096;

/// Binds every listener address, reporting the first that is unusable. The
/// returned sockets reserve the addresses: the caller keeps them alive while
/// the snapshot is prepared (DNS can take seconds) and the server is built,
/// and drops them right before `Server::run` re-binds.
fn probe_listeners(listeners: &[CompiledListener]) -> Result<Vec<TcpListener>, Problem> {
    let problem = |i: usize, reason: &str| {
        Problem::new(
            LISTENER_UNAVAILABLE,
            format!("/spec/listeners/{i}/address"),
            format!("cannot bind listener: {reason}"),
        )
    };
    let mut held = Vec::with_capacity(listeners.len());
    for (i, listener) in listeners.iter().enumerate() {
        // Whether a wildcard and a specific address on one port can coexist
        // depends on the OS, so overlap is rejected up front, uniformly.
        if listeners[..i]
            .iter()
            .any(|earlier| overlaps(earlier.address, listener.address))
        {
            return Err(problem(i, "address overlaps another listener"));
        }
        match TcpListener::bind(listener.address) {
            Ok(socket) => held.push(socket),
            Err(error) => return Err(problem(i, &error.kind().to_string())),
        }
    }
    Ok(held)
}

/// While true (from hook installation until the listeners accept connections)
/// any panic terminates the process. Cleared by the readiness thread.
static FATAL: AtomicBool = AtomicBool::new(false);

thread_local! {
    /// Set on the `first-prepare` thread while it prepares a first snapshot
    /// (see `contained`): a panic there is a NACK even while `FATAL` is set.
    static CONTAINED: Cell<bool> = const { Cell::new(false) };
}

/// Runs `f` with panics on this thread contained: the hook logs them as not
/// fatal and `f`'s panic comes back as `Err`. A managed node waits for its
/// first snapshot with `FATAL` set for as long as the control plane takes,
/// and that snapshot is control-plane input: a panic preparing it must be
/// a NACK, not an exit that systemd would turn into a restart loop on the
/// same revision (spec §3.3 step 5). Panics on other threads, and on this
/// one outside `f`, stay fatal. Standalone never calls it.
pub(crate) fn contained<T>(f: impl FnOnce() -> T) -> std::thread::Result<T> {
    struct Reset;
    impl Drop for Reset {
        fn drop(&mut self) {
            CONTAINED.with(|c| c.set(false));
        }
    }
    CONTAINED.with(|c| c.set(true));
    let _reset = Reset;
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(f))
}

/// Pingora has no panic containment of its own, but tokio contains panics in
/// request tasks (the connection is dropped, the process lives). That is the
/// behaviour wanted once serving: Pingora and h2 have panics reachable from
/// client or upstream input, and exiting on them would turn one bad request
/// into a full outage. During startup the opposite holds: Pingora binds
/// listeners in spawned tokio tasks and `expect`s the result, so a bind failure
/// would panic a task that tokio swallows, leaving a running process with a
/// dead listener. The hook therefore always logs one safe JSON line and exits
/// with `exit::IO` only while `FATAL` is set and the panicking thread is not
/// inside `contained` (or on the access-log thread, see below). Unlike `panic = "abort"` it behaves identically in debug builds
/// (the CLI tests). The line never carries the panic payload.
///
/// Once serving, the managed mode's two threads get their own non-fatal
/// events instead of "a request task panicked": `managed_client_panic` on the
/// distribution client's thread (the client restarts, or a task on its
/// runtime that tokio caught ends its stream) and `managed_apply_panic` on the
/// apply thread (the snapshot is NACKed `INTERNAL`). Every panic still gets
/// exactly one line, with its own location.
pub(crate) fn install_panic_hook() {
    FATAL.store(true, Ordering::SeqCst);
    std::panic::set_hook(Box::new(|info| {
        use std::io::Write;
        // The access-log writer is ours, not request-driven, and cannot panic
        // in normal operation. If it ever dies the gateway would silently stop
        // producing access logs, so that is treated as fatal in every phase.
        let on_access_log_thread = std::thread::current().name() == Some(ACCESS_LOG_THREAD);
        let contained = CONTAINED.try_with(Cell::get).unwrap_or(false);
        let fatal = (FATAL.load(Ordering::SeqCst) && !contained) || on_access_log_thread;
        let location = info
            .location()
            .map(|l| format!("{}:{}", safe_source_path(l.file()), l.line()))
            .unwrap_or_default();
        let thread = std::thread::current();
        let (event, message) = if fatal {
            (
                "runtime_panic",
                "the gateway hit an unrecoverable runtime error and is exiting",
            )
        } else if contained {
            (
                "runtime_panic",
                "preparing the first snapshot failed unexpectedly; it is refused and the gateway keeps waiting",
            )
        } else if thread.name() == Some(client::CLIENT_THREAD) {
            (
                "managed_client_panic",
                "the distribution client panicked; it restarts or its stream ends, and the gateway keeps serving",
            )
        } else if thread.name() == Some(client::APPLY_THREAD) {
            (
                "managed_apply_panic",
                "applying a snapshot failed unexpectedly; it is refused as INTERNAL and the gateway keeps serving",
            )
        } else {
            (
                "runtime_panic",
                "a request task panicked; its connection was dropped and the gateway keeps serving",
            )
        };
        let line = json!({
            "level": "error",
            "event": event,
            "location": location,
            "fatal": fatal,
            "message": message,
        });
        let _ = writeln!(std::io::stderr(), "{line}");
        if fatal {
            std::process::exit(i32::from(exit::IO));
        }
    }));
}

/// Reduces a panic source path to what is safe to log. Dependency sources have
/// absolute paths under the builder's home directory
/// (`/home/u/.cargo/registry/src/index.crates.io-x/pingora-core-0.9.1/src/a.rs`),
/// so only the part from the crate directory onward is kept.
fn safe_source_path(file: &str) -> String {
    for marker in ["/registry/src/", "/git/checkouts/"] {
        if let Some((_, rest)) = file.split_once(marker) {
            let skip = if marker == "/git/checkouts/" { 2 } else { 1 };
            let parts: Vec<&str> = rest.split('/').collect();
            return parts[skip.min(parts.len())..].join("/");
        }
    }
    if file.starts_with('/') || file.contains(":\\") {
        // Some other absolute path (a path dependency or an out-of-tree build):
        // keep it only from a known workspace directory, else the file name.
        for dir in ["/crates/", "/apps/"] {
            if let Some(i) = file.rfind(dir) {
                return file[i + 1..].to_string();
            }
        }
        return file.rsplit(['/', '\\']).next().unwrap_or("").to_string();
    }
    file.to_string()
}

/// How long the readiness check waits for the listeners. It must exceed
/// Pingora's retry budget for a busy address (30 attempts, one second apart).
const READY_TIMEOUT: Duration = Duration::from_secs(35);

/// The address a local client can use to reach a listener: wildcard binds are
/// reached through loopback of the same family.
fn connect_target(address: SocketAddr) -> SocketAddr {
    let ip = match address.ip() {
        IpAddr::V4(ip) if ip.is_unspecified() => IpAddr::V4(Ipv4Addr::LOCALHOST),
        IpAddr::V6(ip) if ip.is_unspecified() => IpAddr::V6(Ipv6Addr::LOCALHOST),
        ip => ip,
    };
    SocketAddr::new(ip, address.port())
}

/// Polls until every address accepts a TCP connection or `timeout` passes.
fn wait_for_listeners(addresses: &[SocketAddr], timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    let mut pending: Vec<SocketAddr> = addresses.iter().copied().map(connect_target).collect();
    loop {
        pending.retain(|a| TcpStream::connect_timeout(a, Duration::from_millis(200)).is_err());
        if pending.is_empty() {
            return true;
        }
        if Instant::now() >= deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
}

/// Ends the startup phase once every listener accepts connections: logs
/// `event=ready` and lets request-path panics stop being fatal. If they never
/// do (Pingora gave up binding), reports `LISTENER_UNAVAILABLE` and exits.
/// Raises `ready` for the admin socket, which is already serving by then,
/// then calls `on_ready` (systemd notification, or the managed first ACK).
/// `addresses` also holds the metrics endpoint; `listeners` counts only the
/// proxy listeners.
fn spawn_readiness(
    addresses: Vec<SocketAddr>,
    listeners: usize,
    ready: Arc<AtomicBool>,
    on_ready: Box<dyn FnOnce() + Send>,
) {
    std::thread::Builder::new()
        .name("readiness".into())
        .spawn(move || {
            if wait_for_listeners(&addresses, READY_TIMEOUT) {
                // Never filtered by log_level: operators wait for this line.
                emit_lifecycle("ready", json!({ "listeners": listeners }));
                // FATAL first: a reload admitted once `ready` is up may panic
                // in prepare, and that must not exit the process.
                FATAL.store(false, Ordering::SeqCst);
                ready.store(true, Ordering::SeqCst);
                on_ready();
            } else {
                eprintln!(
                    "{}",
                    json!({
                        "level": "error",
                        "code": LISTENER_UNAVAILABLE,
                        "message": "listeners did not accept connections after startup"
                    })
                );
                std::process::exit(i32::from(exit::IO));
            }
        })
        .expect("spawn readiness thread");
}

/// True when binding both addresses would contend for the same port on the
/// same address family: identical IPs, or either side is the wildcard.
fn overlaps(a: SocketAddr, b: SocketAddr) -> bool {
    a.port() == b.port()
        && a.is_ipv4() == b.is_ipv4()
        && (a.ip() == b.ip() || a.ip().is_unspecified() || b.ip().is_unspecified())
}

/// Exit code for a startup problem: unreadable files and unresolvable
/// endpoints are I/O (3); unusable TLS material or plugins are configuration (1).
pub(crate) fn exit_code(problem: &Problem) -> u8 {
    match problem.code {
        TLS_UNAVAILABLE
        | ENDPOINT_UNRESOLVED
        | PLUGIN_UNAVAILABLE
        | METRICS_UNAVAILABLE
        | LISTENER_UNAVAILABLE
        | admin::ADMIN_UNAVAILABLE => exit::IO,
        _ => exit::CONFIG,
    }
}

/// Binds the admin socket (V6a). Serving starts once the reloader exists.
pub(crate) fn start_admin(socket_path: &Path) -> Result<admin::AdminSocket, Problem> {
    admin::bind(socket_path)
}

pub(crate) const METRICS_POINTER: &str = "/spec/telemetry/metrics_address";

/// Applies `level`, routes Pingora's own log and the event lines through the
/// access-log queue, and opens the metrics endpoint at `address`. Binding
/// happens here, before traffic, so a busy address fails startup with
/// `METRICS_UNAVAILABLE` at `pointer` (the native or the bootstrap field).
pub(crate) fn start_telemetry(
    address: &str,
    level: Level,
    pointer: &str,
    log: &AccessLog,
) -> Result<(Arc<GatewayTelemetry>, SocketAddr), Problem> {
    set_level(level);
    install_pingora_log(log.clone());
    // Events written by background threads (the JWKS refresher) share the
    // bounded queue, so an unread stderr cannot stall them.
    install_sink(log.clone());
    let address: SocketAddr = address.parse().map_err(|_| {
        Problem::new(
            codes::INVALID_ADDRESS,
            pointer,
            "metrics_address must be an IP address and port",
        )
    })?;
    let metrics = Metrics::new(env!("CARGO_PKG_VERSION"));
    let server = MetricsServer::start(address, Arc::clone(&metrics)).map_err(|error| {
        Problem::new(
            METRICS_UNAVAILABLE,
            pointer,
            format!("cannot bind the metrics endpoint: {}", error.kind()),
        )
    })?;
    let dropped = log.clone();
    metrics.register_counter(
        "access_log_dropped_total",
        "Access-log and event lines dropped because the queue was full.",
        move || dropped.dropped() as f64,
    );
    Ok((Arc::new(GatewayTelemetry::new(metrics)), server.address()))
}

pub(crate) fn fail(output: Output, problem: Problem) -> u8 {
    let code = exit_code(&problem);
    output::problems(output, &[problem]);
    code
}

/// The first generation: TLS material, plugins and snapshot prepared, and
/// every listener address reserved by a probe socket.
pub(crate) struct FirstGeneration {
    snapshot: Snapshot,
    tls: Vec<Option<TlsSettings>>,
    probes: Vec<TcpListener>,
    addresses: Vec<SocketAddr>,
    listeners: Vec<Value>,
    /// The listeners' certificate cells: forgotten again if this generation
    /// is dropped before it starts serving (a prepare that answered too
    /// late, a stop that raced the hand-over).
    registered: gateway_runtime::RegisteredCells<'static>,
}

impl FirstGeneration {
    /// The first configuration's backend ids, for
    /// `Metrics::backends_published` (E3): its callers publish them once the
    /// metrics registry exists, so upstream-health samples are recorded for
    /// these backends (and those of later reloads) until a prune drops them.
    pub(crate) fn backend_ids(&self) -> impl Iterator<Item = String> + '_ {
        self.snapshot.config().backends.iter().map(|b| b.id.clone())
    }
}

/// The startup steps before any socket is handed to Pingora, in order:
/// `check_refs`, `listener_tls_with`, `PluginSet::prepare` (plugin roots resolve against
/// `config_dir`), `PythonSet::prepare`, the panic hook, `probe_listeners`, `Snapshot::prepare`,
/// `bind_introspection`.
/// Standalone `serve` and the first managed snapshot share it.
pub(crate) fn prepare_first(
    config: CompiledConfig,
    config_dir: &Path,
    secrets: &SecretBundle,
) -> Result<FirstGeneration, Problem> {
    // References are checked against the bundle, and certificates and keys
    // are checked, before any socket is bound.
    if let Some(problem) = gateway_config::check_refs(&config, secrets)
        .into_iter()
        .next()
    {
        return Err(problem);
    }
    let tls = gateway_runtime::listener_tls_with(
        &config.listeners,
        secrets,
        gateway_runtime::listener_certs(),
    )?;
    // The listeners' certificate cells are registered now; a later failure
    // of this prepare takes them (and their keys) out again.
    let registered = gateway_runtime::listener_certs().registered_for(&config.listeners);
    // Plugin bundles are read and compiled, and the Lua executor started,
    // before any socket is bound.
    let plugins = PluginSet::prepare(&config, config_dir)?.map(Arc::new);
    // The same for Python plugin servers: an unreachable or mismatched server
    // refuses the start (exit 3 / 1) before any socket is bound.
    let (python, _) = PythonSet::prepare(&config, None)?;
    let python = python.map(Arc::new);
    install_panic_hook();
    // Fail fast with a clear error if a listener address cannot be bound.
    // Every probe socket stays open until all listeners are checked, so
    // addresses that collide with each other are caught too, and they are held
    // through snapshot preparation and server construction; they are released
    // immediately before Pingora binds again.
    let probes = probe_listeners(&config.listeners)?;
    let addresses = config.listeners.iter().map(|l| l.address).collect();
    let listeners = config
        .listeners
        .iter()
        .map(|l| json!({ "id": l.id, "address": l.address.to_string(), "http2": l.http2 }))
        .collect();
    let snapshot = Snapshot::prepare(config, 1)?
        .with_plugins(plugins)
        .with_python(python);
    // The introspection clients take their credentials from this bundle (only a
    // managed node has one: a standalone process refuses the kind). A CA file or
    // a secret that cannot be used refuses the start before any socket is bound.
    snapshot.bind_introspection(secrets)?;
    Ok(FirstGeneration {
        snapshot,
        tls,
        probes,
        addresses,
        listeners,
        registered,
    })
}

/// What differs between standalone and managed once the first generation is
/// prepared.
pub(crate) struct GenerationRun {
    pub output: Output,
    /// Lower-case hex SHA-256 of the first configuration's bytes.
    pub sha256: String,
    /// The path a reload resolves against: the configuration file, or the
    /// bootstrap file in managed mode.
    pub reload_path: PathBuf,
    /// Builds the reloader from the shared parts (`Reloader::new` with the
    /// file loader, or `Reloader::new_managed`).
    pub reloader: Box<dyn FnOnce(ReloaderParts) -> Reloader>,
    pub telemetry: Arc<GatewayTelemetry>,
    pub metrics_address: SocketAddr,
    pub log: AccessLog,
    pub admin: Arc<admin::AdminState>,
    /// Standalone: served here once the reloader exists. Managed: `None`,
    /// the admin socket is already serving.
    pub admin_socket: Option<admin::AdminSocket>,
    /// Called once with the reloader (SIGHUP attach, managed apply).
    pub on_reloader: Box<dyn FnOnce(Arc<Reloader>)>,
    /// Called on the readiness thread once every listener accepts.
    pub on_ready: Box<dyn FnOnce() + Send>,
    /// Managed: the stop flag of `gatewayd`'s own SIGTERM/SIGINT handler,
    /// so a stop at the hand-over is not lost (`NoUpgradeShutdown`).
    /// Standalone: `None`.
    pub early_stop: Option<Arc<AtomicBool>>,
}

/// Starts serving the first generation and runs Pingora until shutdown.
pub(crate) fn serve_generation(first: FirstGeneration, run: GenerationRun) -> u8 {
    let FirstGeneration {
        snapshot,
        tls,
        probes,
        addresses,
        listeners,
        registered,
    } = first;
    // From here the generation is served; its cells stay for the process.
    registered.keep();
    // The process-wide JWKS refresher (one `jwks-refresh` thread) starts
    // after telemetry, so its lines go through the event queue. Every JWKS
    // cache of the first generation is registered with it; JWT routes answer
    // 503 jwks_unavailable until a cache's first fetch succeeds.
    let jwks = match JwksRefreshers::start() {
        Ok(jwks) => jwks,
        Err(_) => {
            output::problems(
                run.output,
                &[Problem::new(
                    SIGNAL_UNAVAILABLE,
                    "",
                    "cannot start the JWKS refresher",
                )],
            );
            return exit::IO;
        }
    };
    let telemetry = run.telemetry;
    // One process-wide `upstream-health` thread runs every active probe
    // (E3), idle when no backend has `active` health. Like the JWKS
    // refresher, its event lines go through the event queue.
    let health = match HealthProbes::start(telemetry.clone()) {
        Ok(health) => health,
        Err(_) => {
            output::problems(
                run.output,
                &[Problem::new(
                    HEALTH_UNAVAILABLE,
                    "",
                    "cannot start the upstream health thread",
                )],
            );
            return exit::IO;
        }
    };
    let first = Generation::new(snapshot);
    jwks.add(first.snapshot.policies().jwks_sources());
    health.add(first.snapshot.probe_targets());
    let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
    let tracker = Arc::new(GenerationTracker::new(first));
    if spawn_janitor(Arc::clone(&tracker), telemetry.clone()).is_err() {
        output::problems(
            run.output,
            &[Problem::new(
                SIGNAL_UNAVAILABLE,
                "",
                "cannot start the generation janitor",
            )],
        );
        return exit::IO;
    }
    let admin_state = run.admin;
    let reloader = Arc::new((run.reloader)(ReloaderParts {
        path: run.reload_path,
        loader: Box::new(|_: &Path| Err(Vec::new())),
        prepare: Box::new(prepare_generation),
        prepare_timeout: PREPARE_TIMEOUT,
        store: Arc::clone(&store),
        tracker: Arc::clone(&tracker),
        telemetry: telemetry.clone(),
        ready: Arc::clone(&admin_state.ready),
        shutting_down: Arc::clone(&admin_state.shutting_down),
        initial_sha256: run.sha256,
        jwks: Arc::clone(&jwks),
        health: Arc::clone(&health),
    }));
    let _ = admin_state.listeners.set(json!(listeners));
    let _ = admin_state.reloader.set(Arc::clone(&reloader));
    (run.on_reloader)(Arc::clone(&reloader));
    let _admin = match run.admin_socket {
        Some(socket) => match admin::serve(socket, Arc::clone(&admin_state)) {
            Ok(server) => Some(server),
            Err(e) => {
                return fail(
                    run.output,
                    Problem::new(
                        admin::ADMIN_UNAVAILABLE,
                        "/spec/admin/socket_path",
                        format!("cannot start the admin server: {}", e.kind()),
                    ),
                );
            }
        },
        None => None,
    };
    let metrics = Arc::clone(telemetry.metrics());
    let generation = Arc::clone(&store);
    metrics.register_gauge(
        "generation",
        "Configuration generation serving new requests.",
        move || generation.load().generation() as f64,
    );
    // Files are read once (listener files cannot change without a restart);
    // a listener that names its certificate by reference is read from its
    // certificate cell at scrape time, so a rotation is followed.
    let file_not_after =
        gateway_runtime::listener_certificate_not_after(&store.load().config().listeners);
    metrics.register_labelled_gauge(
        "listener_certificate_not_after_seconds",
        "Expiry of each HTTPS listener's certificate, in Unix seconds.",
        "listener",
        move || {
            let mut all = file_not_after.clone();
            all.extend(gateway_runtime::listener_certs().not_after());
            all
        },
    );
    metrics.register_labelled_gauge(
        "listener_client_ca_not_after_seconds",
        "Earliest expiry among a listener's client CA certificates, in Unix seconds.",
        "listener",
        || client_ca_not_after(gateway_runtime::listener_certs()),
    );
    // Read from the store at scrape time, so a reload that publishes a new
    // snapshot is followed without re-registering.
    let jwks_store = Arc::clone(&store);
    metrics.register_labelled_gauge(
        "jwks_age_seconds",
        "Seconds since each JWT policy's JWKS was last fetched.",
        "policy",
        move || {
            let now = std::time::Instant::now();
            jwks_store
                .load()
                .policies()
                .jwks_sources()
                .iter()
                .filter_map(|s| {
                    s.cache
                        .age(now)
                        .map(|age| (s.policy_id.clone(), age.as_secs_f64()))
                })
                .collect()
        },
    );
    // Read from the active generation at scrape time (E3 §7). The rows come
    // merged per address, in backend-id then configuration order.
    let health_store = Arc::clone(&store);
    metrics.register_pair_gauge(
        "upstream_endpoint_healthy",
        "1 when an endpoint of a backend with health is usable, else 0 (unhealthy, ejected or half-open), in the active generation.",
        ("backend", "endpoint"),
        move || health_store.load().health().gauge(Instant::now()),
    );
    register_lua_queue_depth(&metrics, &store);
    register_python_server_metrics(&metrics, &store);
    gateway_runtime::register_cache_metrics(&metrics, &store);
    register_credential_metrics(&metrics, &store);
    watch_credential_staleness(&store);
    let hooks = ServerHooks {
        telemetry,
        metrics: Some(metrics),
        ..ServerHooks::default()
    };
    let server = build_server(store, run.log, tls, hooks);
    emit_lifecycle(
        "starting",
        json!({
            "generation": 1,
            "listeners": listeners,
            "metrics_address": run.metrics_address.to_string(),
        }),
    );
    drop(probes);
    let listener_count = addresses.len();
    let mut ready_addresses = addresses;
    ready_addresses.push(run.metrics_address);
    spawn_readiness(
        ready_addresses,
        listener_count,
        Arc::clone(&admin_state.ready),
        run.on_ready,
    );
    server.run(run_args(
        Arc::clone(&admin_state.shutting_down),
        run.early_stop,
    ));
    // `_admin` drops at the end of `run` and unlinks the socket.
    exit::OK
}

/// Under systemd `Type=notify`, start completes only now. Failing to notify
/// never stops the gateway: systemd then times the start out.
pub(crate) fn notify_systemd() {
    if let Err(error) = sd_notify::notify_ready(std::env::var_os("NOTIFY_SOCKET").as_deref()) {
        eprintln!(
            "{}",
            json!({ "level": "warn", "event": "sd_notify_failed", "message": error.kind().to_string() })
        );
    }
}

pub fn run(args: &ServeArgs, path: &Path) -> u8 {
    // Before anything slow: SIGHUP's default action would end the process.
    let sighup = match sighup::install() {
        Ok(slot) => slot,
        Err(_) => {
            output::problems(
                args.output,
                &[Problem::new(
                    SIGNAL_UNAVAILABLE,
                    "",
                    "cannot install the SIGHUP handler",
                )],
            );
            return exit::IO;
        }
    };

    let (config, sha256) = match config_file::load_with_digest(path) {
        Ok(loaded) => loaded,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    // A reload never takes a path from a caller: it re-reads this one.
    let config_path = match std::fs::canonicalize(path) {
        Ok(path) => path,
        Err(e) => {
            output::problems(
                args.output,
                &[Problem::new(
                    config_file::IO_ERROR,
                    "",
                    format!("cannot resolve the configuration path: {}", e.kind()),
                )],
            );
            return exit::IO;
        }
    };

    let unavailable = unavailable_capabilities(&config);
    if !unavailable.is_empty() {
        output::problems(args.output, &unavailable);
        return exit::CONFIG;
    }
    for warning in startup_warnings(&config) {
        eprintln!(
            "{}",
            json!({ "level": "warn", "code": warning.code, "pointer": warning.pointer, "message": warning.message })
        );
    }

    // `plugin_root` is relative to the file, as resolved (a symlinked
    // configuration behaves as a reload does).
    let config_dir = config_path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("/"))
        .to_path_buf();
    let first = match prepare_first(config, &config_dir, &SecretBundle::empty()) {
        Ok(first) => first,
        Err(problem) => return fail(args.output, problem),
    };
    // Admin and telemetry start after every configuration error has been
    // reported, and before the listeners are released to Pingora.
    let spec = &first.snapshot.config().native.spec;
    let admin_socket = match start_admin(Path::new(&spec.admin.socket_path)) {
        Ok(socket) => socket,
        Err(problem) => return fail(args.output, problem),
    };
    let log = AccessLog::start(ACCESS_LOG_CAPACITY);
    let (telemetry, metrics_address) = match start_telemetry(
        &spec.telemetry.metrics_address,
        spec.telemetry.log_level.into(),
        METRICS_POINTER,
        &log,
    ) {
        Ok(started) => started,
        Err(problem) => return fail(args.output, problem),
    };
    telemetry.metrics().backends_published(first.backend_ids());
    let admin = Arc::new(admin::AdminState::new(CAPABILITIES.to_vec(), None));
    serve_generation(
        first,
        GenerationRun {
            output: args.output,
            sha256,
            reload_path: config_path,
            reloader: Box::new(|parts| {
                Reloader::new(ReloaderParts {
                    loader: Box::new(|path: &Path| {
                        config_file::load_with_digest(path)
                            .map(|(config, sha256)| Loaded { config, sha256 })
                            .map_err(|error| error.problems)
                    }),
                    ..parts
                })
            }),
            telemetry,
            metrics_address,
            log,
            admin,
            admin_socket: Some(admin_socket),
            on_reloader: Box::new(move |reloader| sighup.attach(reloader)),
            on_ready: Box::new(notify_systemd),
            early_stop: None,
        },
    )
}

/// The Lua executor's queue gauge. It predates the Python plugin servers and
/// stays Lua only; a Python server's queue is `plugin_server_queue_depth`.
fn register_lua_queue_depth(metrics: &Metrics, store: &Arc<SnapshotStore>) {
    let queue_store = Arc::clone(store);
    metrics.register_gauge(
        "plugin_queue_depth",
        "Lua plugin invocations waiting for an executor thread (Lua only).",
        move || {
            queue_store
                .load()
                .plugins()
                .map_or(0, PluginSet::queue_depth) as f64
        },
    );
}

/// Whether a series is a gauge or a counter.
enum SeriesKind {
    Gauge,
    Counter,
}

type StatusValue = fn(&ServerStatus) -> f64;
type Series = (&'static str, &'static str, SeriesKind, StatusValue);

/// The scrape-time families of the Python plugin servers (C4 spec 11.1).
fn python_server_series() -> [Series; 6] {
    [
        (
            "plugin_server_up",
            "1 when the plugin server is connected and handshaken, else 0, in the active generation.",
            SeriesKind::Gauge,
            |s| if s.up { 1.0 } else { 0.0 },
        ),
        (
            "plugin_server_in_flight",
            "Calls in flight to the plugin server, in the active generation.",
            SeriesKind::Gauge,
            |s| s.in_flight as f64,
        ),
        (
            "plugin_server_queue_depth",
            "Calls waiting for a free slot of the plugin server, in the active generation.",
            SeriesKind::Gauge,
            |s| s.queue_depth as f64,
        ),
        (
            "plugin_circuit_state",
            "Circuit of the plugin server: 0 closed, 1 half-open, 2 open, in the active generation.",
            SeriesKind::Gauge,
            |s| s.circuit.gauge(),
        ),
        (
            "plugin_circuit_opens_total",
            "Times the circuit of the plugin server opened (restarts from 0 when a reload replaces the server's client).",
            SeriesKind::Counter,
            |s| s.circuit_opens as f64,
        ),
        (
            "plugin_server_reconnects_total",
            "Reconnects to the plugin server after the first connection (restarts from 0 when a reload replaces the server's client).",
            SeriesKind::Counter,
            |s| s.reconnects as f64,
        ),
    ]
}

/// One `(server id, value)` row per plugin server of `set`; none without one.
fn python_rows(set: Option<&PythonSet>, value: StatusValue) -> Vec<(String, f64)> {
    set.map(|set| {
        set.status()
            .iter()
            .map(|s| (s.id.clone(), value(s)))
            .collect()
    })
    .unwrap_or_default()
}

/// The credential set families, read from the active generation at scrape
/// time. Labels are key set ids and closed results: never a consumer, a
/// tenant or a credential.
fn register_credential_metrics(metrics: &Metrics, store: &Arc<SnapshotStore>) {
    let s = Arc::clone(store);
    metrics.register_labelled_gauge(
        "credential_set_entries",
        "Credentials in each key set the active generation declares.",
        "key_set",
        move || {
            s.load()
                .policies()
                .credential_status(Instant::now())
                .into_iter()
                .map(|c| (c.key_set, c.entries as f64))
                .collect()
        },
    );
    let s = Arc::clone(store);
    metrics.register_labelled_gauge(
        "credential_set_generation",
        "Generation of each key set held in memory (0 before a set arrived).",
        "key_set",
        move || {
            s.load()
                .policies()
                .credential_status(Instant::now())
                .into_iter()
                .map(|c| (c.key_set, c.generation as f64))
                .collect()
        },
    );
    let s = Arc::clone(store);
    metrics.register_labelled_gauge(
        "credential_set_age_seconds",
        "Seconds since each key set was last set, changed or confirmed by the control plane.",
        "key_set",
        move || {
            s.load()
                .policies()
                .credential_status(Instant::now())
                .into_iter()
                .filter_map(|c| c.age_seconds.map(|age| (c.key_set, age as f64)))
                .collect()
        },
    );
    let s = Arc::clone(store);
    metrics.register_labelled_counter(
        "credential_stale_accepts_total",
        "Requests accepted on a key set older than max_stale_seconds (accept_last_known).",
        "key_set",
        move || {
            s.load()
                .policies()
                .credential_status(Instant::now())
                .into_iter()
                .map(|c| (c.key_set, c.stale_accepts as f64))
                .collect()
        },
    );
    for (name, help, delta) in [
        (
            "credential_set_apply_total",
            "Full credential sets answered, by key set and result.",
            false,
        ),
        (
            "credential_delta_total",
            "Credential deltas answered, by key set and result.",
            true,
        ),
    ] {
        let s = Arc::clone(store);
        metrics.register_pair_counter(name, help, ("key_set", "result"), move || {
            let at = usize::from(delta) * 2;
            s.load()
                .policies()
                .credential_status(Instant::now())
                .into_iter()
                .flat_map(|c| {
                    [
                        (
                            (c.key_set.clone(), "ack".to_string()),
                            c.answered[at] as f64,
                        ),
                        ((c.key_set, "nack".to_string()), c.answered[at + 1] as f64),
                    ]
                })
                .collect()
        });
    }
}

/// How often the staleness of the key sets is looked at. A set goes stale by
/// the clock, not by an event, so a thread of its own reports it whether or
/// not traffic arrives.
const CREDENTIAL_WATCH_PERIOD: Duration = Duration::from_secs(5);

/// Reports each change of a key set between stale and not stale once:
/// `credential_set_stale` when the copy this node holds is older than the
/// posture allows, `credential_set_recovered` when it is current again.
/// Fields are the key set id and an age in seconds, never a value of a set.
#[derive(Default)]
struct StaleWatch {
    stale: std::collections::HashSet<String>,
}

impl StaleWatch {
    /// `states` is `(key set, state, age in seconds)` for every declared
    /// set, as `PolicySet::credential_status` reports it.
    fn changes(
        &mut self,
        states: &[(String, &'static str, Option<u64>)],
    ) -> Vec<(&'static str, String, Option<u64>)> {
        let mut out = Vec::new();
        for (key_set, state, age) in states {
            let is_stale = *state == "stale";
            if is_stale && self.stale.insert(key_set.clone()) {
                out.push(("credential_set_stale", key_set.clone(), *age));
            } else if !is_stale && self.stale.remove(key_set) {
                out.push(("credential_set_recovered", key_set.clone(), *age));
            }
        }
        // A set the active generation no longer declares is forgotten.
        self.stale
            .retain(|id| states.iter().any(|(k, _, _)| k == id));
        out
    }
}

fn watch_credential_staleness(store: &Arc<SnapshotStore>) {
    let store = Arc::clone(store);
    let spawned = std::thread::Builder::new()
        .name("credential-watch".into())
        .spawn(move || {
            let mut watch = StaleWatch::default();
            loop {
                std::thread::sleep(CREDENTIAL_WATCH_PERIOD);
                let states: Vec<_> = store
                    .load()
                    .policies()
                    .credential_status(Instant::now())
                    .into_iter()
                    .map(|c| (c.key_set, c.state, c.age_seconds))
                    .collect();
                for (event, key_set, age) in watch.changes(&states) {
                    let level = if event == "credential_set_stale" {
                        gateway_runtime::Level::Warn
                    } else {
                        gateway_runtime::Level::Info
                    };
                    gateway_runtime::emit(
                        level,
                        event,
                        json!({ "key_set": key_set, "age_seconds": age }),
                    );
                }
            }
        });
    // Without the thread the node still serves and still answers 503 on a
    // stale set; it only does not say so in the log.
    if spawned.is_err() {
        gateway_runtime::emit(
            gateway_runtime::Level::Warn,
            "credential_watch_unavailable",
            json!({}),
        );
    }
}

/// Registers the Python plugin server families. Each is read from the active
/// generation of `store` at scrape time, so a reload that publishes a new
/// snapshot is followed without registering again, and a server whose client
/// a reload replaced starts its counters from 0 (a Prometheus counter reset).
/// Rows are `server` ids; there are none when no route binds a Python entry.
fn register_python_server_metrics(metrics: &Metrics, store: &Arc<SnapshotStore>) {
    for (name, help, kind, value) in python_server_series() {
        let source = Arc::clone(store);
        let read = move || python_rows(source.load().python(), value);
        let added = match kind {
            SeriesKind::Gauge => metrics.register_labelled_gauge(name, help, "server", read),
            SeriesKind::Counter => metrics.register_labelled_counter(name, help, "server", read),
        };
        debug_assert!(added, "{name} is registered once");
    }
}

#[cfg(test)]
mod tests {
    use gateway_distribution::client;

    use super::{
        CAPABILITIES, FATAL, MANAGED_ONLY_CAPABILITIES, PLUGIN_UNAVAILABLE, Problem, SeriesKind,
        StaleWatch, client_ca_not_after, connect_target, exit_code, install_panic_hook, overlaps,
        prepare_first, python_rows, python_server_series, register_lua_queue_depth,
        register_python_server_metrics, safe_source_path, wait_for_listeners,
    };
    use gateway_config::SecretBundle;

    fn addr(s: &str) -> std::net::SocketAddr {
        s.parse().unwrap()
    }

    #[test]
    fn wildcard_overlaps_specific_address_on_the_same_port() {
        assert!(overlaps(addr("0.0.0.0:8080"), addr("127.0.0.1:8080")));
        assert!(overlaps(addr("127.0.0.1:8080"), addr("0.0.0.0:8080")));
        assert!(overlaps(addr("[::]:8080"), addr("[::1]:8080")));
    }

    #[test]
    fn different_ports_or_specific_addresses_do_not_overlap() {
        assert!(!overlaps(addr("0.0.0.0:8080"), addr("127.0.0.1:8081")));
        assert!(!overlaps(addr("127.0.0.1:8080"), addr("127.0.0.2:8080")));
    }

    const CHILD_ENV: &str = "GATEWAYD_PANIC_HOOK_CHILD";

    /// Runs `test` (an `#[ignore]`d re-exec helper below) in a child process.
    fn run_child(test: &str) -> std::process::Output {
        std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", test, "--ignored", "--nocapture"])
            .env(CHILD_ENV, "1")
            .output()
            .unwrap()
    }

    /// Re-exec helpers: they run only in the child spawned by `run_child`.
    /// Startup phase: a panic on another thread must end the process.
    #[test]
    #[ignore = "re-exec helper for panic_hook_exits_3_with_one_safe_line"]
    fn panic_hook_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        install_panic_hook();
        std::thread::spawn(|| panic!("secret-payload-must-not-be-logged"))
            .join()
            .ok();
        // Reached only if the hook failed to exit the process.
        std::thread::sleep(std::time::Duration::from_secs(30));
    }

    /// Serving phase: a request-path panic is logged but the process lives.
    #[test]
    #[ignore = "re-exec helper for panic_hook_after_ready_does_not_exit"]
    fn panic_hook_ready_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        install_panic_hook();
        FATAL.store(false, std::sync::atomic::Ordering::SeqCst);
        let joined = std::thread::spawn(|| panic!("secret-payload-must-not-be-logged")).join();
        assert!(joined.is_err());
        println!("SURVIVED");
    }

    /// Serving phase, but on the access-log thread: still fatal.
    #[test]
    #[ignore = "re-exec helper for panic_hook_access_log_thread_is_always_fatal"]
    fn panic_hook_access_log_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        install_panic_hook();
        FATAL.store(false, std::sync::atomic::Ordering::SeqCst);
        std::thread::Builder::new()
            .name(gateway_runtime::ACCESS_LOG_THREAD.into())
            .spawn(|| panic!("secret-payload-must-not-be-logged"))
            .unwrap()
            .join()
            .ok();
        std::thread::sleep(std::time::Duration::from_secs(30));
    }

    /// Serving phase, on the distribution client's thread: one named line per
    /// panic, and the process lives. Covers a panic the client's restart loop
    /// catches and one in a task on the client's runtime, which tokio catches
    /// (tonic's buffer worker and hyper's connection task run there).
    #[test]
    #[ignore = "re-exec helper for panic_hook_names_a_client_thread_panic"]
    fn panic_hook_client_thread_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        install_panic_hook();
        FATAL.store(false, std::sync::atomic::Ordering::SeqCst);
        let (caught, task_failed) = std::thread::Builder::new()
            .name(client::CLIENT_THREAD.into())
            .spawn(|| {
                let caught =
                    std::panic::catch_unwind(|| panic!("secret-payload-must-not-be-logged"));
                let runtime = tokio::runtime::Builder::new_current_thread()
                    .build()
                    .unwrap();
                let task = runtime.block_on(async {
                    tokio::spawn(async { panic!("secret-payload-must-not-be-logged") }).await
                });
                (caught.is_err(), task.is_err_and(|e| e.is_panic()))
            })
            .unwrap()
            .join()
            .unwrap();
        child_check!(caught, "the client thread's panic was not caught");
        child_check!(task_failed, "the task's panic was not caught by tokio");
        println!("SURVIVED");
    }

    /// Serving phase, on the managed-apply thread: `run_apply` catches the
    /// panic (a NACK `INTERNAL`); the line names the apply, not a request.
    #[test]
    #[ignore = "re-exec helper for panic_hook_names_an_apply_thread_panic"]
    fn panic_hook_apply_thread_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        install_panic_hook();
        FATAL.store(false, std::sync::atomic::Ordering::SeqCst);
        let caught = std::thread::Builder::new()
            .name(client::APPLY_THREAD.into())
            .spawn(|| {
                std::panic::catch_unwind(|| panic!("secret-payload-must-not-be-logged")).is_err()
            })
            .unwrap()
            .join()
            .unwrap();
        child_check!(caught, "the apply thread's panic was not caught");
        println!("SURVIVED");
    }

    /// Startup phase, on the distribution client's thread: still fatal.
    #[test]
    #[ignore = "re-exec helper for panic_hook_names_a_client_thread_panic"]
    fn panic_hook_client_thread_startup_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        install_panic_hook();
        std::thread::Builder::new()
            .name(client::CLIENT_THREAD.into())
            .spawn(|| panic!("secret-payload-must-not-be-logged"))
            .unwrap()
            .join()
            .ok();
        std::thread::sleep(std::time::Duration::from_secs(30));
    }

    /// The JSON lines a child wrote to stderr.
    fn hook_lines(stderr: &str) -> Vec<serde_json::Value> {
        stderr
            .lines()
            .filter(|l| l.starts_with('{'))
            .map(|l| serde_json::from_str(l).unwrap())
            .collect()
    }

    #[test]
    fn panic_hook_names_a_client_thread_panic() {
        let out = run_child("serve::tests::panic_hook_client_thread_child");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(0), "{stdout}\n{stderr}");
        assert!(stdout.contains("SURVIVED"), "{stdout}\n{stderr}");
        // One line for each of the two panics, the tokio-caught one included,
        // each with its own location; none says "a request task panicked".
        let lines = hook_lines(&stderr);
        assert_eq!(lines.len(), 2, "{stderr}");
        for line in &lines {
            assert_eq!(line["event"], "managed_client_panic", "{stderr}");
            assert_eq!(line["level"], "error", "{stderr}");
            assert_eq!(line["fatal"], false, "{stderr}");
            let location = line["location"].as_str().unwrap_or_default();
            assert!(
                location.starts_with("apps/gatewayd/src/serve.rs:"),
                "{stderr}"
            );
        }
        assert_ne!(lines[0]["location"], lines[1]["location"], "{stderr}");
        assert!(!stderr.contains("request task"), "{stderr}");
        assert!(!stderr.contains("secret-payload"), "{stderr}");

        let out = run_child("serve::tests::panic_hook_client_thread_startup_child");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(3), "{stderr}");
        assert!(stderr.contains("\"fatal\":true"), "{stderr}");
        assert!(!stderr.contains("secret-payload"), "{stderr}");
    }

    #[test]
    fn panic_hook_names_an_apply_thread_panic() {
        let out = run_child("serve::tests::panic_hook_apply_thread_child");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(0), "{stdout}\n{stderr}");
        assert!(stdout.contains("SURVIVED"), "{stdout}\n{stderr}");
        let lines = hook_lines(&stderr);
        assert_eq!(lines.len(), 1, "{stderr}");
        assert_eq!(lines[0]["event"], "managed_apply_panic", "{stderr}");
        assert_eq!(lines[0]["fatal"], false, "{stderr}");
        assert!(!stderr.contains("request task"), "{stderr}");
        assert!(!stderr.contains("secret-payload"), "{stderr}");
    }

    #[test]
    fn panic_hook_exits_3_with_one_safe_line() {
        let out = run_child("serve::tests::panic_hook_child");
        assert_eq!(out.status.code(), Some(3));
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(stderr.contains("\"event\":\"runtime_panic\""), "{stderr}");
        assert!(stderr.contains("\"fatal\":true"), "{stderr}");
        assert!(!stderr.contains("secret-payload"), "{stderr}");
        assert_eq!(stderr.lines().filter(|l| l.starts_with('{')).count(), 1);
    }

    #[test]
    fn panic_hook_after_ready_does_not_exit() {
        let out = run_child("serve::tests::panic_hook_ready_child");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(0), "{stderr}");
        assert!(String::from_utf8_lossy(&out.stdout).contains("SURVIVED"));
        assert!(stderr.contains("\"event\":\"runtime_panic\""), "{stderr}");
        assert!(stderr.contains("\"fatal\":false"), "{stderr}");
        assert!(!stderr.contains("secret-payload"), "{stderr}");
        assert_eq!(stderr.lines().filter(|l| l.starts_with('{')).count(), 1);
    }

    #[test]
    fn panic_hook_access_log_thread_is_always_fatal() {
        let out = run_child("serve::tests::panic_hook_access_log_child");
        assert_eq!(out.status.code(), Some(3));
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(stderr.contains("\"fatal\":true"), "{stderr}");
        assert!(!stderr.contains("secret-payload"), "{stderr}");
    }

    #[test]
    fn source_paths_drop_the_home_directory() {
        assert_eq!(
            safe_source_path(
                "/Users/me/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/pingora-core-0.9.1/src/services/listening.rs"
            ),
            "pingora-core-0.9.1/src/services/listening.rs"
        );
        assert_eq!(
            safe_source_path("/home/me/.cargo/git/checkouts/dep-abc123/f00d/src/lib.rs"),
            "src/lib.rs"
        );
        assert_eq!(
            safe_source_path("/home/me/work/gracia/crates/gateway-runtime/src/proxy.rs"),
            "crates/gateway-runtime/src/proxy.rs"
        );
        assert_eq!(safe_source_path("/home/me/other/x.rs"), "x.rs");
        assert_eq!(
            safe_source_path("apps/gatewayd/src/serve.rs"),
            "apps/gatewayd/src/serve.rs"
        );
    }

    #[test]
    fn a_set_going_stale_and_coming_back_is_reported_once_each() {
        let mut watch = StaleWatch::default();
        let fresh = [("partners".to_string(), "fresh", Some(10))];
        let stale = [("partners".to_string(), "stale", Some(1_000))];
        assert!(watch.changes(&fresh).is_empty());
        let first = watch.changes(&stale);
        assert_eq!(
            first,
            [("credential_set_stale", "partners".to_string(), Some(1_000))]
        );
        assert!(watch.changes(&stale).is_empty(), "once per change");
        let back = watch.changes(&fresh);
        assert_eq!(
            back,
            [("credential_set_recovered", "partners".to_string(), Some(10))]
        );
        assert!(watch.changes(&fresh).is_empty());
    }

    #[test]
    fn a_set_that_never_arrived_is_not_stale_and_a_dropped_one_is_forgotten() {
        let mut watch = StaleWatch::default();
        let pending = [("partners".to_string(), "pending", None)];
        assert!(watch.changes(&pending).is_empty());
        watch.changes(&[("partners".to_string(), "stale", Some(5))]);
        assert!(watch.changes(&[]).is_empty());
        // Declared again, stale again: reported again.
        assert_eq!(
            watch
                .changes(&[("partners".to_string(), "stale", Some(6))])
                .len(),
            1
        );
    }

    #[test]
    fn wildcard_listeners_are_probed_through_loopback() {
        assert_eq!(connect_target(addr("0.0.0.0:80")), addr("127.0.0.1:80"));
        assert_eq!(connect_target(addr("[::]:80")), addr("[::1]:80"));
        assert_eq!(connect_target(addr("10.1.2.3:80")), addr("10.1.2.3:80"));
    }

    #[test]
    fn the_capability_list_is_unique_and_lists_every_name_once() {
        let mut names = CAPABILITIES.to_vec();
        // The list has no pinned order: each name has to be there once.
        assert!(names.contains(&"python_plugins"));
        assert!(names.contains(&"jwt_identity"));
        assert!(names.contains(&"authorization"));
        assert!(names.contains(&"response_cache"));
        assert!(names.contains(&"jwt_profile"));
        let listed = names.len();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), listed, "a capability is listed twice");
    }

    #[test]
    fn the_downstream_client_certificate_names_are_listed_by_every_node() {
        // Presence only: no count and no order is pinned.
        for name in ["client_auth", "client_cert"] {
            assert!(CAPABILITIES.contains(&name), "{name} is not listed");
            assert!(!MANAGED_ONLY_CAPABILITIES.contains(&name), "{name}");
        }
    }

    #[test]
    fn the_downstream_client_certificate_names_are_listed_by_every_node_and_the_managed_one_by_managed_nodes()
     {
        // A standalone node refuses `credential_set` and must not claim to
        // enforce it; a managed node lists the name. Presence only.
        assert!(!CAPABILITIES.contains(&"client_cert_sets"));
        assert!(MANAGED_ONLY_CAPABILITIES.contains(&"client_cert_sets"));
        for name in ["client_auth", "client_cert"] {
            assert!(CAPABILITIES.contains(&name), "{name} is not listed");
        }
    }

    /// A self-signed CA certificate and its key, valid for `days` days.
    fn self_signed(name: &str, days: u32) -> (Vec<u8>, Vec<u8>) {
        use openssl::asn1::Asn1Time;
        use openssl::ec::{EcGroup, EcKey};
        use openssl::hash::MessageDigest;
        use openssl::nid::Nid;
        use openssl::pkey::PKey;
        use openssl::x509::extension::{BasicConstraints, KeyUsage};
        use openssl::x509::{X509, X509NameBuilder};
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
        let mut subject = X509NameBuilder::new().unwrap();
        subject.append_entry_by_text("CN", name).unwrap();
        let subject = subject.build();
        let mut b = X509::builder().unwrap();
        b.set_version(2).unwrap();
        b.set_subject_name(&subject).unwrap();
        b.set_issuer_name(&subject).unwrap();
        b.set_pubkey(&key).unwrap();
        b.set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        b.set_not_after(&Asn1Time::days_from_now(days).unwrap())
            .unwrap();
        b.append_extension(BasicConstraints::new().critical().ca().build().unwrap())
            .unwrap();
        b.append_extension(
            KeyUsage::new()
                .critical()
                .key_cert_sign()
                .crl_sign()
                .build()
                .unwrap(),
        )
        .unwrap();
        b.sign(&key, MessageDigest::sha256()).unwrap();
        (
            b.build().to_pem().unwrap(),
            key.private_key_to_pem_pkcs8().unwrap(),
        )
    }

    #[test]
    fn the_client_ca_gauge_has_a_series_only_for_a_client_auth_listener_and_follows_a_reload() {
        use gateway_config::{CompileContext, compile_config, parse_config};
        use gateway_runtime::{ListenerCerts, listener_tls_with};
        let dir = std::env::temp_dir().join(format!("gatewayd-client-ca-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (cert, key) = self_signed("server", 30);
        std::fs::write(dir.join("server.pem"), cert).unwrap();
        std::fs::write(dir.join("server.key"), key).unwrap();
        let ca_file = dir.join("clients.pem");
        let config = |client_auth: bool| {
            let path = concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../../examples/standalone/gateway-minimal.json"
            );
            let mut doc: serde_json::Value =
                serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
            doc["spec"]["listeners"][0]["protocol"] = serde_json::json!("HTTPS");
            doc["spec"]["listeners"][0]["tls"] = serde_json::json!({
                "certificate_file": dir.join("server.pem").to_str().unwrap(),
                "private_key_file": dir.join("server.key").to_str().unwrap(),
            });
            if client_auth {
                doc["spec"]["listeners"][0]["client_auth"] =
                    serde_json::json!({"ca_file": ca_file.to_str().unwrap()});
            }
            let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
            compile_config(native, &CompileContext::standalone()).unwrap()
        };
        let day = 86_400.0;

        // No client_auth: no series at all.
        let certs = ListenerCerts::default();
        let plain = config(false);
        listener_tls_with(&plain.listeners, &SecretBundle::empty(), &certs).unwrap();
        assert!(client_ca_not_after(&certs).is_empty());

        // With client_auth: one series, the earliest expiry of the bundle.
        std::fs::write(&ca_file, self_signed("clients", 10).0).unwrap();
        let with_auth = config(true);
        let certs = ListenerCerts::default();
        listener_tls_with(&with_auth.listeners, &SecretBundle::empty(), &certs).unwrap();
        let series = client_ca_not_after(&certs);
        assert_eq!(series.len(), 1, "{series:?}");
        let (id, first) = series[0].clone();
        assert_eq!(id, with_auth.listeners[0].id);
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs_f64();
        assert!((first - (now + 10.0 * day)).abs() < day, "{first} {now}");

        // A reload that swaps the bundle is followed by the next scrape.
        std::fs::write(&ca_file, self_signed("clients", 40).0).unwrap();
        certs
            .stage(&with_auth, &SecretBundle::empty())
            .unwrap()
            .commit();
        let series = client_ca_not_after(&certs);
        assert_eq!(series.len(), 1, "{series:?}");
        assert!(series[0].1 > first + 25.0 * day, "{series:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn managed_only_capabilities_are_not_in_the_common_list() {
        for name in MANAGED_ONLY_CAPABILITIES {
            assert!(!CAPABILITIES.contains(&name), "{name}");
        }
        for name in [
            "secret_bundle",
            "kubernetes_source",
            "credential_sets",
            "api_key",
            "client_cert_sets",
            "introspection",
        ] {
            assert!(MANAGED_ONLY_CAPABILITIES.contains(&name), "{name}");
        }
        let mut names = MANAGED_ONLY_CAPABILITIES.to_vec();
        let listed = names.len();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), listed, "a capability is listed twice");
    }

    #[test]
    fn every_name_the_shared_capability_vector_requires_is_listed_and_the_document_compiles() {
        use gateway_config::{CompileContext, compile_config, parse_config};
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../contracts/config/test-vectors/required-capabilities-v1.json"
        );
        let vector: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let cases = vector["cases"].as_array().unwrap();
        assert!(cases.len() >= 6);
        for case in cases {
            let name = case["name"].as_str().unwrap();
            let mut document = vector["base"].clone();
            document["spec"]["policies"] = case["policies"].clone();
            document["spec"]["routes"][0]["policy_ids"] = case["route_policy_ids"].clone();
            if let Some(sets) = case.get("credential_sets") {
                document["spec"]["credential_sets"] = sets.clone();
            }
            if let Some(listeners) = case.get("listeners") {
                document["spec"]["listeners"] = listeners.clone();
                document["spec"]["routes"][0]["listener_id"] = listeners[0]["id"].clone();
            }
            if let Some(store) = case.get("response_cache_store") {
                document["spec"]["response_cache_store"] = store.clone();
            }
            let native = parse_config(&serde_json::to_vec(&document).unwrap())
                .unwrap_or_else(|e| panic!("{name}: {e:?}"));
            compile_config(native, &CompileContext::standalone())
                .unwrap_or_else(|e| panic!("{name}: {e:?}"));
            for required in case["required"].as_array().unwrap() {
                let required = required.as_str().unwrap();
                // A name only a managed node lists is not in the common list.
                assert!(
                    CAPABILITIES.contains(&required)
                        || MANAGED_ONLY_CAPABILITIES.contains(&required),
                    "{name}: {required} is not listed"
                );
            }
        }
    }

    #[test]
    fn readiness_waits_for_every_listener() {
        use std::time::Duration;
        let a = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let b = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let both = [a.local_addr().unwrap(), b.local_addr().unwrap()];
        assert!(wait_for_listeners(&both, Duration::from_secs(5)));

        // Port 0 never accepts a connection, a source port is never 0, and no
        // parallel test can bind it. A freed ephemeral port would race with
        // other tests and, on Linux, with TCP simultaneous open.
        let closed: std::net::SocketAddr = "127.0.0.1:0".parse().unwrap();
        let start = std::time::Instant::now();
        assert!(!wait_for_listeners(
            &[both[0], closed],
            Duration::from_millis(300)
        ));
        assert!(start.elapsed() >= Duration::from_millis(300));
    }

    /// `gateway-python.json` on a free listener, its server socket pointing
    /// nowhere, with the given routes binding Python entries.
    fn python_config(plugin_ids: serde_json::Value) -> gateway_config::CompiledConfig {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-python.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let port = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap()
            .port();
        doc["spec"]["listeners"][0]["address"] = serde_json::json!(format!("127.0.0.1:{port}"));
        doc["spec"]["plugin_servers"][0]["socket_path"] =
            serde_json::json!("/tmp/zaaf-serve-test/absent.sock");
        doc["spec"]["routes"][0]["plugin_ids"] = plugin_ids;
        let native = gateway_config::parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        gateway_config::compile_config(native, &gateway_config::CompileContext::standalone())
            .unwrap()
    }

    /// The first start of a Python plugin config maps to the exit codes the
    /// plan promises: an unreachable server is an I/O failure, a mismatch a
    /// configuration one. A pure function: no panic hook is involved.
    #[test]
    fn python_plugin_problems_have_their_exit_codes() {
        let unavailable = Problem::new(
            PLUGIN_UNAVAILABLE,
            "/spec/plugin_servers/0/socket_path",
            "x",
        );
        assert_eq!(exit_code(&unavailable), 3);
        let invalid = Problem::new(
            gateway_runtime::PLUGIN_INVALID,
            "/spec/plugins/0/plugin",
            "x",
        );
        assert_eq!(exit_code(&invalid), 1);
    }

    /// Re-exec helper: `prepare_first` installs the process-wide panic hook
    /// (and sets `FATAL`), so its assertions run in a child process only.
    #[test]
    #[ignore = "re-exec helper for the_first_generation_carries_the_python_set"]
    fn python_first_generation_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        let dir = std::path::Path::new(".");
        // A fail-closed entry on a server nobody listens on refuses the start.
        match prepare_first(
            python_config(serde_json::json!(["add-gateway-header"])),
            dir,
            &SecretBundle::empty(),
        ) {
            Err(error) => {
                child_check!(
                    error.code == PLUGIN_UNAVAILABLE,
                    "unexpected code {}",
                    error.code
                );
                child_check!(exit_code(&error) == 3, "exit code {}", exit_code(&error));
            }
            Ok(_) => child_fail!("the start was not refused"),
        }
        // A fail-open entry only warns, and the snapshot carries the set.
        let Ok(first) = prepare_first(
            python_config(serde_json::json!(["tier-enrich"])),
            dir,
            &SecretBundle::empty(),
        ) else {
            child_fail!("a fail-open entry refused the start");
        };
        child_check!(first.snapshot.python().is_some(), "no set on the snapshot");
        // The first generation holds its listener probe until it is dropped.
        drop(first);
        // No Python entry bound: no set.
        let Ok(none) = prepare_first(
            python_config(serde_json::json!([])),
            dir,
            &SecretBundle::empty(),
        ) else {
            child_fail!("a config without Python entries refused the start");
        };
        child_check!(none.snapshot.python().is_none(), "a set without entries");
        println!("FIRST_GENERATION_OK");
    }

    /// The minimal example on a free listener, its route behind an
    /// introspection policy whose client secret is `idp-client-secret`.
    fn introspection_config(ca_file: Option<&str>) -> gateway_config::CompiledConfig {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let port = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap()
            .port();
        doc["spec"]["listeners"][0]["address"] = serde_json::json!(format!("127.0.0.1:{port}"));
        let mut policy = serde_json::json!({
            "id": "idp", "kind": "introspection", "endpoint": "https://idp.example.test/introspect",
            "issuer": "https://idp.example.test", "audience": "orders",
            "client_auth": {"type": "client_secret_basic", "client_id": "gateway",
                            "client_secret_ref": "idp-client-secret"},
            "allow_any_authenticated": true
        });
        if let Some(ca_file) = ca_file {
            policy["ca_file"] = serde_json::json!(ca_file);
        }
        doc["spec"]["policies"] = serde_json::json!([policy]);
        doc["spec"]["routes"][0]["policy_ids"] = serde_json::json!(["idp"]);
        let native = gateway_config::parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        gateway_config::compile_config(native, &gateway_config::CompileContext::standalone())
            .unwrap()
    }

    /// Re-exec helper (`prepare_first` installs the process-wide panic hook).
    #[test]
    #[ignore = "re-exec helper for the_first_generation_binds_its_introspection_clients"]
    fn introspection_first_generation_child() {
        if std::env::var_os(CHILD_ENV).is_none() {
            return;
        }
        let dir = std::path::Path::new(".");
        let secret = gateway_config::SecretEntry {
            id: "idp-client-secret".into(),
            version: "1".into(),
            media_type: "text/plain".into(),
            sha256: openssl::sha::sha256(b"a-long-client-secret"),
            value: gateway_config::Secret::new(b"a-long-client-secret".to_vec()),
        };
        let bundle = SecretBundle::from_entries(vec![secret]).unwrap();
        // A CA file that is not there refuses the start: no fall back to the system store.
        match prepare_first(
            introspection_config(Some("/nonexistent/zaaf-idp-ca.pem")),
            dir,
            &bundle,
        ) {
            Err(error) => {
                child_check!(error.code == "TLS_UNAVAILABLE", "code {}", error.code);
                child_check!(
                    error.pointer == "/spec/policies/0/ca_file",
                    "pointer {}",
                    error.pointer
                );
                child_check!(exit_code(&error) == 3, "exit code {}", exit_code(&error));
            }
            Ok(_) => child_fail!("an unusable ca_file did not refuse the start"),
        }
        // A secret the bundle lacks refuses it too.
        match prepare_first(introspection_config(None), dir, &SecretBundle::empty()) {
            Err(error) => child_check!(
                error.code == gateway_config::SECRET_MISSING,
                "code {}",
                error.code
            ),
            Ok(_) => child_fail!("a missing secret did not refuse the start"),
        }
        // With the secret the first generation carries its clients.
        let Ok(first) = prepare_first(introspection_config(None), dir, &bundle) else {
            child_fail!("a usable introspection policy refused the start");
        };
        child_check!(
            first.snapshot.introspection().map(|set| set.len()) == Some(1),
            "the snapshot is not bound"
        );
        println!("FIRST_GENERATION_OK");
    }

    #[test]
    fn the_first_generation_binds_its_introspection_clients() {
        let out = run_child("serve::tests::introspection_first_generation_child");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(0), "{stdout}\n{stderr}");
        assert!(stdout.contains("FIRST_GENERATION_OK"), "{stdout}\n{stderr}");
    }

    #[test]
    fn the_first_generation_carries_the_python_set() {
        let out = run_child("serve::tests::python_first_generation_child");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(0), "{stdout}\n{stderr}");
        assert!(stdout.contains("FIRST_GENERATION_OK"), "{stdout}\n{stderr}");
    }
    // --- Python plugin server metrics at scrape time -----------------------------

    use std::sync::Arc;

    use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
    use gateway_runtime::python_plugin::circuit::State;
    use gateway_runtime::python_plugin::client::ServerStatus;
    use gateway_runtime::python_plugin::plugin_proto::ExecuteRequest;
    use gateway_runtime::{PythonSet, Snapshot, SnapshotStore};
    use gateway_telemetry::Metrics;
    use serde_json::{Value, json};

    #[test]
    fn no_python_set_means_no_server_rows() {
        for (_, _, _, read) in python_server_series() {
            assert!(python_rows(None, read).is_empty());
        }
    }

    #[test]
    fn the_server_families_are_new_names() {
        let names: Vec<&str> = python_server_series().iter().map(|s| s.0).collect();
        assert_eq!(
            names,
            [
                "plugin_server_up",
                "plugin_server_in_flight",
                "plugin_server_queue_depth",
                "plugin_circuit_state",
                "plugin_circuit_opens_total",
                "plugin_server_reconnects_total",
            ]
        );
    }

    #[test]
    fn each_family_reads_its_own_field_of_the_status() {
        let status = ServerStatus {
            id: "enrich".into(),
            state: "connected",
            circuit: State::HalfOpen,
            in_flight: 3,
            queue_depth: 4,
            last_error_code: None,
            connected_at_ms: Some(1),
            up: true,
            circuit_opens: 7,
            reconnects: 9,
        };
        let values: Vec<(&str, f64)> = python_server_series()
            .iter()
            .map(|(name, _, _, read)| (*name, read(&status)))
            .collect();
        assert_eq!(
            values,
            [
                ("plugin_server_up", 1.0),
                ("plugin_server_in_flight", 3.0),
                ("plugin_server_queue_depth", 4.0),
                ("plugin_circuit_state", 1.0),
                ("plugin_circuit_opens_total", 7.0),
                ("plugin_server_reconnects_total", 9.0),
            ]
        );
        let down = ServerStatus {
            up: false,
            circuit: State::Open,
            ..status.clone()
        };
        assert_eq!(python_server_series()[0].3(&down), 0.0);
        assert_eq!(python_server_series()[3].3(&down), 2.0);
        let closed = ServerStatus {
            circuit: State::Closed,
            ..status
        };
        assert_eq!(python_server_series()[3].3(&closed), 0.0);
    }

    #[test]
    fn counters_are_counters_and_gauges_are_gauges() {
        let kinds: Vec<bool> = python_server_series()
            .iter()
            .map(|(_, _, kind, _)| matches!(kind, SeriesKind::Counter))
            .collect();
        assert_eq!(kinds, [false, false, false, false, true, true]);
    }

    /// `gateway-python.json` with only the fail-open entry bound, so an absent
    /// server starts the gateway (spec 9.6), a failure threshold of 1 so one
    /// failed call opens the circuit, and `tweak` applied last.
    fn scrape_config(tweak: impl FnOnce(&mut Value)) -> CompiledConfig {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-python.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let server = &mut doc["spec"]["plugin_servers"][0];
        server["socket_path"] = json!("/nonexistent-zaaf-plugin-dir/enrich.sock");
        server["circuit"]["failure_threshold"] = json!(1);
        doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
        tweak(&mut doc);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    /// A snapshot of `config`, its Python set prepared the way a reload does:
    /// against the set of the generation that is active (`previous`).
    fn snapshot(config: CompiledConfig, generation: u64, previous: Option<&Snapshot>) -> Snapshot {
        let (python, _) =
            PythonSet::prepare(&config, previous.and_then(|snapshot| snapshot.python())).unwrap();
        Snapshot::prepare(config, generation)
            .unwrap()
            .with_python(python.map(Arc::new))
    }

    /// The sample of `name{server="id"}` in a scrape, if any.
    fn sample(text: &str, name: &str, id: &str) -> Option<f64> {
        let key = format!("gatewayd_{name}{{server=\"{id}\"}} ");
        text.lines()
            .find_map(|line| line.strip_prefix(&key))
            .map(|value| value.parse().unwrap())
    }

    fn scrape(store: &Arc<SnapshotStore>) -> String {
        let metrics = Metrics::new("test");
        register_python_server_metrics(&metrics, store);
        metrics.render()
    }

    #[test]
    fn the_families_have_help_type_and_no_rows_without_a_python_entry() {
        let minimal = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let native = parse_config(&std::fs::read(minimal).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        let store = Arc::new(SnapshotStore::new(snapshot(config, 1, None)));
        let text = scrape(&store);
        for (name, _, kind, _) in python_server_series() {
            let kind = match kind {
                SeriesKind::Gauge => "gauge",
                SeriesKind::Counter => "counter",
            };
            assert!(
                text.contains(&format!("# TYPE gatewayd_{name} {kind}\n")),
                "{name}: {text}"
            );
            assert!(text.contains(&format!("# HELP gatewayd_{name} ")), "{name}");
            assert!(
                !text.contains(&format!("gatewayd_{name}{{")),
                "{name} has a row without a server: {text}"
            );
        }
    }

    #[test]
    fn the_scrape_reads_the_active_generation_and_a_replaced_client_starts_from_zero() {
        // Generation 1: the circuit of `enrich` opens (one failed call, no
        // connection).
        let first = snapshot(scrape_config(|_| {}), 1, None);
        let step = first.python().unwrap().step("tier-enrich").unwrap();
        let (client, binding) = (Arc::clone(&step.client), Arc::clone(&step.binding));
        let failed = gateway_runtime::python_plugin::block_on(async move {
            client.call(&binding, ExecuteRequest::default(), None).await
        });
        assert!(failed.result.is_err());
        let store = Arc::new(SnapshotStore::new(first));
        let metrics = Metrics::new("test");
        register_python_server_metrics(&metrics, &store);
        let before = metrics.render();
        assert_eq!(
            sample(&before, "plugin_circuit_opens_total", "enrich"),
            Some(1.0),
            "{before}"
        );
        assert_eq!(sample(&before, "plugin_circuit_state", "enrich"), Some(2.0));
        assert_eq!(sample(&before, "plugin_server_up", "enrich"), Some(0.0));
        assert_eq!(
            sample(&before, "plugin_server_in_flight", "enrich"),
            Some(0.0)
        );
        assert_eq!(
            sample(&before, "plugin_server_queue_depth", "enrich"),
            Some(0.0)
        );
        assert_eq!(
            sample(&before, "plugin_server_reconnects_total", "enrich"),
            Some(0.0)
        );

        // Generation 2 changes only an entry's deadline: the server's client
        // is carried over, so its counters and its open circuit are too.
        let kept = snapshot(
            scrape_config(|doc| doc["spec"]["plugins"][1]["deadline_ms"] = json!(30)),
            2,
            Some(&store.load()),
        );
        store.publish(kept).unwrap();
        let carried = metrics.render();
        assert_eq!(
            sample(&carried, "plugin_circuit_opens_total", "enrich"),
            Some(1.0),
            "{carried}"
        );
        assert_eq!(
            sample(&carried, "plugin_circuit_state", "enrich"),
            Some(2.0)
        );

        // Generation 3 changes the server's definition: a new client. The
        // same registered metrics now read it, with the counters back at 0.
        let replaced = snapshot(
            scrape_config(|doc| {
                doc["spec"]["plugin_servers"][0]["max_in_flight"] = json!(63);
            }),
            3,
            Some(&store.load()),
        );
        store.publish(replaced).unwrap();
        let after = metrics.render();
        assert_eq!(
            sample(&after, "plugin_circuit_opens_total", "enrich"),
            Some(0.0),
            "{after}"
        );
        assert_eq!(sample(&after, "plugin_circuit_state", "enrich"), Some(0.0));

        // Generation 4 binds another server id: the first id's rows are gone
        // from the scrape (they read the active generation, not a remembered one).
        let third = snapshot(
            scrape_config(|doc| {
                doc["spec"]["plugin_servers"][0]["id"] = json!("other");
                doc["spec"]["plugins"][0]["server"] = json!("other");
                doc["spec"]["plugins"][1]["server"] = json!("other");
            }),
            4,
            Some(&store.load()),
        );
        store.publish(third).unwrap();
        let last = metrics.render();
        assert_eq!(sample(&last, "plugin_server_up", "enrich"), None, "{last}");
        assert_eq!(
            sample(&last, "plugin_server_up", "other"),
            Some(0.0),
            "{last}"
        );
    }

    #[test]
    fn a_server_no_route_binds_has_no_row() {
        let config = scrape_config(|doc| doc["spec"]["routes"][0]["plugin_ids"] = json!([]));
        let store = Arc::new(SnapshotStore::new(snapshot(config, 1, None)));
        let text = scrape(&store);
        assert_eq!(sample(&text, "plugin_server_up", "enrich"), None, "{text}");
    }

    #[test]
    fn the_lua_queue_help_says_lua_only() {
        let minimal = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let native = parse_config(&std::fs::read(minimal).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        let store = Arc::new(SnapshotStore::new(snapshot(config, 1, None)));
        let metrics = Metrics::new("test");
        register_lua_queue_depth(&metrics, &store);
        let text = metrics.render();
        let help = text
            .lines()
            .find(|line| line.starts_with("# HELP gatewayd_plugin_queue_depth "))
            .unwrap_or_else(|| panic!("no help line: {text}"));
        assert!(help.ends_with("(Lua only)."), "{help}");
        assert!(text.contains("gatewayd_plugin_queue_depth 0\n"), "{text}");
    }
}
