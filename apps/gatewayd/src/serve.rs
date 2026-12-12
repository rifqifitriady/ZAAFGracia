use std::net::{SocketAddr, TcpListener};
use std::sync::Arc;

use gateway_config::{CompiledListener, Problem};
use gateway_runtime::{
    AccessLog, Snapshot, SnapshotStore, build_server, startup_warnings, unavailable_capabilities,
};
use pingora::server::RunArgs;
use serde_json::json;

use crate::cli::ServeArgs;
use crate::{config_file, exit, output};

pub const LISTENER_UNAVAILABLE: &str = "LISTENER_UNAVAILABLE";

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

/// Pingora binds listeners inside spawned tokio tasks and `expect`s the result,
/// so a late bind failure would panic a task that tokio swallows, leaving a
/// running process with a dead listener. A process-wide hook turns any panic
/// into a logged exit with `exit::IO`. Unlike `panic = "abort"` it works in
/// debug builds (the CLI tests) and also runs for panics on other threads. The
/// line carries only the source location, never the panic payload.
fn install_panic_hook() {
    std::panic::set_hook(Box::new(|info| {
        use std::io::Write;
        let location = info
            .location()
            .map(|l| format!("{}:{}", l.file(), l.line()))
            .unwrap_or_default();
        let line = json!({
            "level": "error",
            "event": "runtime_panic",
            "location": location,
            "message": "the gateway hit an unrecoverable runtime error and is exiting"
        });
        let _ = writeln!(std::io::stderr(), "{line}");
        std::process::exit(i32::from(exit::IO));
    }));
}

/// True when binding both addresses would contend for the same port on the
/// same address family: identical IPs, or either side is the wildcard.
fn overlaps(a: SocketAddr, b: SocketAddr) -> bool {
    a.port() == b.port()
        && a.is_ipv4() == b.is_ipv4()
        && (a.ip() == b.ip() || a.ip().is_unspecified() || b.ip().is_unspecified())
}

pub fn run(args: &ServeArgs) -> u8 {
    let config = match config_file::load(&args.config) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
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

    let listeners: Vec<_> = config
        .listeners
        .iter()
        .map(|l| json!({ "id": l.id, "address": l.address.to_string(), "http2": l.http2 }))
        .collect();
    let snapshot = match Snapshot::prepare(config, 1) {
        Ok(snapshot) => snapshot,
        Err(problem) => {
            output::problems(args.output, &[problem]);
            return exit::IO;
        }
    };
    let store = Arc::new(SnapshotStore::new(snapshot));
    let server = build_server(store, AccessLog::start(ACCESS_LOG_CAPACITY));
    eprintln!(
        "{}",
        json!({ "level": "info", "event": "starting", "generation": 1, "listeners": listeners })
    );
    drop(probes);
    server.run(RunArgs::default());
    exit::OK
}

#[cfg(test)]
mod tests {
    use super::{install_panic_hook, overlaps};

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

    /// Runs only inside the child process spawned by the test below.
    #[test]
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

    #[test]
    fn panic_hook_exits_3_with_one_safe_line() {
        let out = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "serve::tests::panic_hook_child", "--nocapture"])
            .env(CHILD_ENV, "1")
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(3));
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(stderr.contains("\"event\":\"runtime_panic\""), "{stderr}");
        assert!(!stderr.contains("secret-payload"), "{stderr}");
    }
}
