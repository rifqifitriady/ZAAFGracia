use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use gateway_config::{CompiledConfig, CompiledListener, Problem, codes};
use gateway_runtime::{
    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, GatewayTelemetry, Generation,
    GenerationTracker, HealthProbes, JwksRefreshers, Loaded, PLUGIN_UNAVAILABLE, PREPARE_TIMEOUT,
    PluginSet, Reloader, ReloaderParts, ServerHooks, Snapshot, SnapshotStore, TLS_UNAVAILABLE,
    build_server, emit_lifecycle, install_pingora_log, install_sink, listener_tls,
    prepare_generation, run_args, set_level, spawn_janitor, startup_warnings,
    unavailable_capabilities,
};
use gateway_telemetry::{Metrics, MetricsServer};
use serde_json::json;

use crate::cli::ServeArgs;
use crate::{admin, config_file, exit, output, sd_notify, sighup};

pub const LISTENER_UNAVAILABLE: &str = "LISTENER_UNAVAILABLE";
pub const METRICS_UNAVAILABLE: &str = "METRICS_UNAVAILABLE";
/// A startup thread or signal handler could not be created.
const SIGNAL_UNAVAILABLE: &str = "SIGNAL_UNAVAILABLE";
/// The upstream health thread or its runtime could not be created (E3).
const HEALTH_UNAVAILABLE: &str = "HEALTH_UNAVAILABLE";

/// Capabilities `/v1/status` lists as enforced.
const CAPABILITIES: [&str; 15] = [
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
    "client_ip",
    "ip_access",
    "cors",
];

/// Access log queue length; entries beyond it are dropped and counted.
const ACCESS_LOG_CAPACITY: usize = 4096;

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

/// Pingora has no panic containment of its own, but tokio contains panics in
/// request tasks (the connection is dropped, the process lives). That is the
/// behaviour wanted once serving: Pingora and h2 have panics reachable from
/// client or upstream input, and exiting on them would turn one bad request
/// into a full outage. During startup the opposite holds: Pingora binds
/// listeners in spawned tokio tasks and `expect`s the result, so a bind failure
/// would panic a task that tokio swallows, leaving a running process with a
/// dead listener. The hook therefore always logs one safe JSON line and exits
/// with `exit::IO` only while `FATAL` is set (or on the access-log thread, see
/// below). Unlike `panic = "abort"` it behaves identically in debug builds
/// (the CLI tests). The line never carries the panic payload.
fn install_panic_hook() {
    FATAL.store(true, Ordering::SeqCst);
    std::panic::set_hook(Box::new(|info| {
        use std::io::Write;
        // The access-log writer is ours, not request-driven, and cannot panic
        // in normal operation. If it ever dies the gateway would silently stop
        // producing access logs, so that is treated as fatal in every phase.
        let on_access_log_thread = std::thread::current().name() == Some(ACCESS_LOG_THREAD);
        let fatal = FATAL.load(Ordering::SeqCst) || on_access_log_thread;
        let location = info
            .location()
            .map(|l| format!("{}:{}", safe_source_path(l.file()), l.line()))
            .unwrap_or_default();
        let line = json!({
            "level": "error",
            "event": "runtime_panic",
            "location": location,
            "fatal": fatal,
            "message": if fatal {
                "the gateway hit an unrecoverable runtime error and is exiting"
            } else {
                "a request task panicked; its connection was dropped and the gateway keeps serving"
            }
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
/// Raises `ready` for the admin socket, which is already serving by then.
/// `addresses` also holds the metrics endpoint; `listeners` counts only the
/// proxy listeners.
fn spawn_readiness(addresses: Vec<SocketAddr>, listeners: usize, ready: Arc<AtomicBool>) {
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
                // Under systemd `Type=notify`, start completes only now. Failing to
                // notify never stops the gateway: systemd then times the start out.
                if let Err(error) = sd_notify::notify_ready(std::env::var_os("NOTIFY_SOCKET").as_deref()) {
                    eprintln!(
                        "{}",
                        json!({ "level": "warn", "event": "sd_notify_failed", "message": error.kind().to_string() })
                    );
                }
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
fn exit_code(problem: &Problem) -> u8 {
    match problem.code {
        TLS_UNAVAILABLE
        | ENDPOINT_UNRESOLVED
        | PLUGIN_UNAVAILABLE
        | METRICS_UNAVAILABLE
        | admin::ADMIN_UNAVAILABLE => exit::IO,
        _ => exit::CONFIG,
    }
}

/// Binds the admin socket (V6a). Serving starts once the reloader exists.
fn start_admin(config: &CompiledConfig) -> Result<admin::AdminSocket, Problem> {
    admin::bind(Path::new(&config.native.spec.admin.socket_path))
}

/// Applies `log_level`, routes Pingora's own log and the event lines through
/// the access-log queue, and opens the metrics endpoint. Binding happens here, before
/// traffic, so a busy address fails startup with `METRICS_UNAVAILABLE`.
fn start_telemetry(
    config: &CompiledConfig,
    log: &AccessLog,
) -> Result<(Arc<GatewayTelemetry>, SocketAddr), Problem> {
    let telemetry = &config.native.spec.telemetry;
    set_level(telemetry.log_level.into());
    install_pingora_log(log.clone());
    // Events written by background threads (the JWKS refresher) share the
    // bounded queue, so an unread stderr cannot stall them.
    install_sink(log.clone());
    let pointer = "/spec/telemetry/metrics_address";
    let address: SocketAddr = telemetry.metrics_address.parse().map_err(|_| {
        Problem::new(
            codes::INVALID_ADDRESS,
            pointer,
            "metrics_address must be an IP address and port",
        )
    })?;
    let metrics = Metrics::new(env!("CARGO_PKG_VERSION"));
    // Upstream-health samples are recorded for these backends (and those of
    // later reloads) until a prune drops them.
    metrics.backends_published(config.backends.iter().map(|b| b.id.clone()));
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

fn fail(args: &ServeArgs, problem: Problem) -> u8 {
    let code = exit_code(&problem);
    output::problems(args.output, &[problem]);
    code
}

pub fn run(args: &ServeArgs) -> u8 {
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

    let (config, sha256) = match config_file::load_with_digest(&args.config) {
        Ok(loaded) => loaded,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    // A reload never takes a path from a caller: it re-reads this one.
    let config_path = match std::fs::canonicalize(&args.config) {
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

    // Certificates and keys are checked before any socket is bound.
    let tls = match listener_tls(&config.listeners) {
        Ok(tls) => tls,
        Err(problem) => return fail(args, problem),
    };

    // Plugin bundles are read and compiled, and the Lua executor started,
    // before any socket is bound. `plugin_root` is relative to the file, as
    // resolved (a symlinked configuration behaves as a reload does).
    let config_dir = config_path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("/"));
    let plugins = match PluginSet::prepare(&config, config_dir) {
        Ok(plugins) => plugins.map(Arc::new),
        Err(problem) => return fail(args, problem),
    };

    install_panic_hook();

    // Fail fast with a clear error if a listener address cannot be bound.
    // Every probe socket stays open until all listeners are checked, so
    // addresses that collide with each other are caught too, and they are held
    // through snapshot preparation and server construction; they are released
    // immediately before Pingora binds again.
    let probes = match probe_listeners(&config.listeners) {
        Ok(probes) => probes,
        Err(problem) => {
            output::problems(args.output, &[problem]);
            return exit::IO;
        }
    };

    let addresses: Vec<SocketAddr> = config.listeners.iter().map(|l| l.address).collect();
    let listeners: Vec<_> = config
        .listeners
        .iter()
        .map(|l| json!({ "id": l.id, "address": l.address.to_string(), "http2": l.http2 }))
        .collect();
    let snapshot = match Snapshot::prepare(config, 1) {
        Ok(snapshot) => snapshot.with_plugins(plugins),
        Err(problem) => return fail(args, problem),
    };
    // Admin and telemetry start after every configuration error has been
    // reported, and before the listeners are released to Pingora.
    let admin_socket = match start_admin(snapshot.config()) {
        Ok(socket) => socket,
        Err(problem) => return fail(args, problem),
    };
    let log = AccessLog::start(ACCESS_LOG_CAPACITY);
    let (telemetry, metrics_address) = match start_telemetry(snapshot.config(), &log) {
        Ok(started) => started,
        Err(problem) => return fail(args, problem),
    };
    // The process-wide JWKS refresher (one `jwks-refresh` thread) starts
    // after telemetry, so its lines go through the event queue. Every JWKS
    // cache of the first generation is registered with it; JWT routes answer
    // 503 jwks_unavailable until a cache's first fetch succeeds.
    let jwks = match JwksRefreshers::start() {
        Ok(jwks) => jwks,
        Err(_) => {
            output::problems(
                args.output,
                &[Problem::new(
                    SIGNAL_UNAVAILABLE,
                    "",
                    "cannot start the JWKS refresher",
                )],
            );
            return exit::IO;
        }
    };
    // One process-wide `upstream-health` thread runs every active probe
    // (E3), idle when no backend has `active` health. Like the JWKS
    // refresher, its event lines go through the event queue.
    let health = match HealthProbes::start(telemetry.clone()) {
        Ok(health) => health,
        Err(_) => {
            output::problems(
                args.output,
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
            args.output,
            &[Problem::new(
                SIGNAL_UNAVAILABLE,
                "",
                "cannot start the generation janitor",
            )],
        );
        return exit::IO;
    }
    let ready = Arc::new(AtomicBool::new(false));
    let shutting_down = Arc::new(AtomicBool::new(false));
    let reloader = Arc::new(Reloader::new(ReloaderParts {
        path: config_path,
        loader: Box::new(|path: &Path| {
            config_file::load_with_digest(path)
                .map(|(config, sha256)| Loaded { config, sha256 })
                .map_err(|error| error.problems)
        }),
        prepare: Box::new(prepare_generation),
        prepare_timeout: PREPARE_TIMEOUT,
        store: Arc::clone(&store),
        tracker: Arc::clone(&tracker),
        telemetry: telemetry.clone(),
        ready: Arc::clone(&ready),
        shutting_down: Arc::clone(&shutting_down),
        initial_sha256: sha256,
        jwks: Arc::clone(&jwks),
        health: Arc::clone(&health),
    }));
    sighup.attach(Arc::clone(&reloader));
    let admin_state = Arc::new(admin::AdminState {
        reloader: Arc::clone(&reloader),
        ready: Arc::clone(&ready),
        shutting_down: Arc::clone(&shutting_down),
        listeners: json!(listeners),
        capabilities: CAPABILITIES.to_vec(),
    });
    let _admin = match admin::serve(admin_socket, admin_state) {
        Ok(server) => server,
        Err(e) => {
            return fail(
                args,
                Problem::new(
                    admin::ADMIN_UNAVAILABLE,
                    "/spec/admin/socket_path",
                    format!("cannot start the admin server: {}", e.kind()),
                ),
            );
        }
    };
    let metrics = Arc::clone(telemetry.metrics());
    let generation = Arc::clone(&store);
    metrics.register_gauge(
        "generation",
        "Configuration generation serving new requests.",
        move || generation.load().generation() as f64,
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
    let queue_store = Arc::clone(&store);
    metrics.register_gauge(
        "plugin_queue_depth",
        "Lua invocations waiting for an executor thread.",
        move || {
            queue_store
                .load()
                .plugins()
                .map_or(0, PluginSet::queue_depth) as f64
        },
    );
    let hooks = ServerHooks {
        telemetry,
        metrics: Some(metrics),
        ..ServerHooks::default()
    };
    let server = build_server(store, log, tls, hooks);
    emit_lifecycle(
        "starting",
        json!({
            "generation": 1,
            "listeners": listeners,
            "metrics_address": metrics_address.to_string(),
        }),
    );
    drop(probes);
    let listener_count = addresses.len();
    let mut ready_addresses = addresses;
    ready_addresses.push(metrics_address);
    spawn_readiness(ready_addresses, listener_count, Arc::clone(&ready));
    server.run(run_args(Arc::clone(&shutting_down)));
    // `_admin` drops at the end of `run` and unlinks the socket.
    exit::OK
}

#[cfg(test)]
mod tests {
    use super::{
        FATAL, connect_target, install_panic_hook, overlaps, safe_source_path, wait_for_listeners,
    };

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
    fn wildcard_listeners_are_probed_through_loopback() {
        assert_eq!(connect_target(addr("0.0.0.0:80")), addr("127.0.0.1:80"));
        assert_eq!(connect_target(addr("[::]:80")), addr("[::1]:80"));
        assert_eq!(connect_target(addr("10.1.2.3:80")), addr("10.1.2.3:80"));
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
}
