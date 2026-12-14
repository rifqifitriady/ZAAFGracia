//! Client side of the admin socket for `gatewayd reload` and `gatewayd status`.

use std::io::{ErrorKind, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;

use gateway_runtime::{JWKS_PREFETCH, PREPARE_TIMEOUT};
use serde_json::Value;

use crate::cli::{AdminArgs, Output};
use crate::{exit, output};

/// Slack for reading the file, compiling it and the admin round trip.
const CLIENT_MARGIN: Duration = Duration::from_secs(10);

/// How long the client waits for an answer: the reload's prepare deadline
/// (30 s) plus the JWKS prefetch (5 s) plus a margin, 45 s in all. Derived
/// from the runtime's constants so it cannot fall below them.
const CLIENT_TIMEOUT: Duration = PREPARE_TIMEOUT
    .saturating_add(JWKS_PREFETCH)
    .saturating_add(CLIENT_MARGIN);

/// A reply from the admin socket.
struct Reply {
    status: u16,
    body: Value,
}

enum Failure {
    Connect(std::io::Error),
    /// The socket did not answer within the client's timeout.
    Timeout,
    /// Any other I/O error on the connection, such as a reset.
    Io(std::io::Error),
    Malformed,
}

pub fn run(args: &AdminArgs, method: &str, path: &str) -> u8 {
    run_with_timeout(args, method, path, CLIENT_TIMEOUT)
}

fn run_with_timeout(args: &AdminArgs, method: &str, path: &str, timeout: Duration) -> u8 {
    let reply = match exchange(&args.socket, method, path, timeout) {
        Ok(reply) => reply,
        Err(Failure::Connect(error)) => {
            let hint = if error.kind() == ErrorKind::PermissionDenied {
                " (is this user in the gateway's group?)"
            } else {
                ""
            };
            eprintln!(
                "error: cannot connect to the admin socket: {}{hint}",
                error.kind()
            );
            return exit::IO;
        }
        Err(Failure::Timeout) => {
            eprintln!("error: the admin socket did not answer in time");
            return exit::IO;
        }
        Err(Failure::Io(error)) => {
            eprintln!(
                "error: the connection to the admin socket failed: {}",
                error.kind()
            );
            return exit::IO;
        }
        Err(Failure::Malformed) => {
            eprintln!("error: the admin socket sent a malformed response");
            return exit::IO;
        }
    };
    match args.output {
        Output::Json => output::json(&reply.body),
        Output::Text => print_text(path, reply.status, &reply.body),
    }
    match reply.status {
        200 => exit::OK,
        409 | 422 => exit::CONFIG,
        _ => exit::IO,
    }
}

/// A socket timeout surfaces as `WouldBlock` (Unix) or `TimedOut`; anything
/// else, a reset included, is a connection failure.
fn io_failure(error: std::io::Error) -> Failure {
    match error.kind() {
        ErrorKind::WouldBlock | ErrorKind::TimedOut => Failure::Timeout,
        _ => Failure::Io(error),
    }
}

fn exchange(socket: &Path, method: &str, path: &str, timeout: Duration) -> Result<Reply, Failure> {
    let mut stream = UnixStream::connect(socket).map_err(Failure::Connect)?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let request = format!(
        "{method} {path} HTTP/1.1\r\nhost: gatewayd\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
    );
    let mut response = Vec::new();
    stream
        .write_all(request.as_bytes())
        .and_then(|()| stream.read_to_end(&mut response).map(|_| ()))
        .map_err(io_failure)?;
    let split = response
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or(Failure::Malformed)?;
    let status: u16 = std::str::from_utf8(&response[..split])
        .ok()
        .and_then(|head| head.split(' ').nth(1))
        .and_then(|code| code.parse().ok())
        .unwrap_or(0);
    let body = serde_json::from_slice(&response[split + 4..]).unwrap_or(Value::Null);
    Ok(Reply { status, body })
}

fn print_text(path: &str, status: u16, body: &Value) {
    if status != 200 {
        let code = body["code"].as_str().unwrap_or("error");
        eprintln!(
            "error[{code}]: {}",
            body["title"].as_str().unwrap_or("request failed")
        );
        for e in body["errors"].as_array().into_iter().flatten() {
            eprintln!(
                "  error[{}] {}: {}",
                e["code"].as_str().unwrap_or(""),
                e["pointer"].as_str().unwrap_or(""),
                e["message"].as_str().unwrap_or("")
            );
        }
        return;
    }
    if path == "/v1/reload" {
        let unchanged = if body["changed"] == false {
            ", configuration file unchanged"
        } else {
            ""
        };
        println!(
            "reloaded: generation {} (previous {}){unchanged}",
            body["generation"], body["previous"]
        );
        for w in body["warnings"].as_array().into_iter().flatten() {
            eprintln!(
                "warn[{}] {}: {}",
                w["code"].as_str().unwrap_or(""),
                w["pointer"].as_str().unwrap_or(""),
                w["message"].as_str().unwrap_or("")
            );
        }
    } else {
        for line in status_lines(body) {
            println!("{line}");
        }
    }
}

/// The text form of `GET /v1/status`: a summary line, the last reload, and
/// one line per backend with upstream health.
fn status_lines(body: &Value) -> Vec<String> {
    let mut lines = vec![format!(
        "generation {}, ready {}, shutting down {}, config sha256 {}",
        body["generation"],
        body["ready"],
        body["shutting_down"],
        body["config_sha256"].as_str().unwrap_or("")
    )];
    if let Some(last) = body["last_reload"].as_object() {
        lines.push(format!(
            "last reload: {} ({})",
            last["result"].as_str().unwrap_or(""),
            last["trigger"].as_str().unwrap_or("")
        ));
    }
    for b in body["upstream_health"].as_array().into_iter().flatten() {
        lines.push(format!(
            "upstream {}: {} of {} endpoints healthy, {} half-open, {} ejected, {} excluded",
            b["backend"].as_str().unwrap_or(""),
            b["healthy"],
            b["endpoints"],
            b["half_open"],
            b["ejected"],
            b["excluded"]
        ));
    }
    lines
}

#[cfg(test)]
mod tests {
    use std::os::unix::net::UnixListener;
    use std::time::Instant;

    use super::*;

    /// A socket that answers 200 `{}` after `delay` (one connection).
    fn slow_socket(delay: Duration) -> (std::path::PathBuf, std::path::PathBuf) {
        let dir = std::path::PathBuf::from(format!(
            "/tmp/zaaf-client-{}-{}",
            std::process::id(),
            delay.as_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir(&dir).unwrap();
        let path = dir.join("s.sock");
        let listener = UnixListener::bind(&path).unwrap();
        std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut head = Vec::new();
            let mut byte = [0u8; 1];
            while !head.ends_with(b"\r\n\r\n") && stream.read_exact(&mut byte).is_ok() {
                head.push(byte[0]);
            }
            std::thread::sleep(delay);
            let _ = stream.write_all(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}");
        });
        (dir, path)
    }

    #[test]
    fn the_client_waits_for_prepare_prefetch_and_a_margin() {
        assert!(CLIENT_TIMEOUT >= PREPARE_TIMEOUT + JWKS_PREFETCH + Duration::from_secs(5));
        assert_eq!(CLIENT_TIMEOUT, Duration::from_secs(45));
    }

    #[test]
    fn an_answer_inside_the_limit_is_returned() {
        let (dir, path) = slow_socket(Duration::from_millis(600));
        let started = Instant::now();
        let reply = exchange(&path, "POST", "/v1/reload", Duration::from_secs(5));
        assert!(matches!(reply, Ok(Reply { status: 200, .. })));
        assert!(started.elapsed() >= Duration::from_millis(600));
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn no_answer_inside_the_limit_is_a_timeout_not_a_hang() {
        let (dir, path) = slow_socket(Duration::from_millis(1500));
        let started = Instant::now();
        let reply = exchange(&path, "POST", "/v1/reload", Duration::from_millis(300));
        assert!(matches!(reply, Err(Failure::Timeout)));
        assert!(started.elapsed() < Duration::from_millis(1400));
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn only_a_read_or_write_timeout_is_reported_as_a_timeout() {
        use std::io::{Error, ErrorKind};
        for kind in [ErrorKind::WouldBlock, ErrorKind::TimedOut] {
            assert!(matches!(io_failure(Error::from(kind)), Failure::Timeout));
        }
        for kind in [ErrorKind::ConnectionReset, ErrorKind::BrokenPipe] {
            assert!(matches!(io_failure(Error::from(kind)), Failure::Io(_)));
        }
    }

    #[test]
    fn status_text_has_one_line_per_backend_with_health() {
        let body = serde_json::json!({
            "generation": 3, "ready": true, "shutting_down": false, "config_sha256": "ab",
            "last_reload": { "result": "ok", "trigger": "admin" },
            "upstream_health": [
                { "backend": "pool", "endpoints": 4, "healthy": 1, "half_open": 0, "ejected": 3, "excluded": 2 }
            ]
        });
        assert_eq!(
            status_lines(&body),
            [
                "generation 3, ready true, shutting down false, config sha256 ab",
                "last reload: ok (admin)",
                "upstream pool: 1 of 4 endpoints healthy, 0 half-open, 3 ejected, 2 excluded",
            ]
        );
    }
}
