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

/// Binds every listener address once, reporting the first that is unusable.
fn probe_listeners(listeners: &[CompiledListener]) -> Result<(), Problem> {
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
    Ok(())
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

    // Fail fast with a clear error if a listener address cannot be bound:
    // Pingora panics on a bind failure once the server runs. Every probe
    // socket stays open until all listeners are checked, so addresses that
    // collide with each other are caught too; the sockets are released just
    // before Pingora binds again.
    if let Err(problem) = probe_listeners(&config.listeners) {
        output::problems(args.output, &[problem]);
        return exit::IO;
    }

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
    server.run(RunArgs::default());
    exit::OK
}

#[cfg(test)]
mod tests {
    use super::overlaps;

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
}
