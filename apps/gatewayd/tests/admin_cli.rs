//! `gatewayd reload` and `gatewayd status` against a real `gatewayd serve` and
//! against fake admin sockets.

use std::io::{Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

use serde_json::{Value, json};

fn bin() -> &'static str {
    env!("CARGO_BIN_EXE_gatewayd")
}

fn run(args: &[&str]) -> Output {
    Command::new(bin()).args(args).output().unwrap()
}

/// A fresh 0700 directory under /tmp: a macOS temp path is too long for an
/// AF_UNIX socket path.
fn private_dir() -> PathBuf {
    static COUNTER: AtomicU32 = AtomicU32::new(0);
    let dir = Path::new("/tmp").join(format!(
        "zaaf-acli-{}-{}",
        std::process::id(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir(&dir).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    dir
}

struct Served {
    child: Child,
    socket: PathBuf,
    config: PathBuf,
    dir: PathBuf,
}

impl Drop for Served {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn minimal(listener: &str, socket: &Path) -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(listener);
    doc["spec"]["admin"]["socket_path"] = json!(socket.to_string_lossy());
    // Port 0: gateways started in parallel must not share the example's
    // fixed metrics port.
    doc["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:0");
    doc
}

/// A free listener address, picked by bind-and-drop as the other serve tests
/// do (the compiler refuses port 0); `serve` retries when the port is lost.
fn free_listener_address() -> String {
    std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .to_string()
}

fn try_serve() -> Option<Served> {
    let dir = private_dir();
    let socket = dir.join("admin.sock");
    let config = dir.join("gateway.json");
    std::fs::write(
        &config,
        minimal(&free_listener_address(), &socket).to_string(),
    )
    .unwrap();
    let child = Command::new(bin())
        .args(["serve", "--config", config.to_str().unwrap()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let mut served = Served {
        child,
        socket,
        config,
        dir,
    };
    let deadline = Instant::now() + Duration::from_secs(40);
    while Instant::now() < deadline {
        // The gateway exited (most likely it lost the port race): give up.
        if served.child.try_wait().unwrap().is_some() {
            return None;
        }
        let out = run(&[
            "status",
            "--socket",
            served.socket.to_str().unwrap(),
            "--output",
            "json",
        ]);
        if out.status.code() == Some(0)
            && serde_json::from_slice::<Value>(&out.stdout).unwrap()["ready"] == true
        {
            return Some(served);
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    panic!("gatewayd did not become ready");
}

fn serve() -> Served {
    for _ in 0..5 {
        if let Some(served) = try_serve() {
            return served;
        }
    }
    panic!("gatewayd never started");
}

#[test]
fn reload_and_status_report_generations_and_exit_codes() {
    let served = serve();
    let socket = served.socket.to_str().unwrap();
    let ok = run(&["reload", "--socket", socket, "--output", "json"]);
    assert_eq!(
        ok.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&ok.stderr)
    );
    let body: Value = serde_json::from_slice(&ok.stdout).unwrap();
    assert_eq!(
        (
            body["generation"].as_u64(),
            body["previous"].as_u64(),
            body["changed"].as_bool()
        ),
        (Some(2), Some(1), Some(false))
    );

    std::fs::write(&served.config, "{ not json").unwrap();
    let rejected = run(&["reload", "--socket", socket]);
    assert_eq!(rejected.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("CONFIG_INVALID"));

    let status = run(&["status", "--socket", socket, "--output", "json"]);
    let body: Value = serde_json::from_slice(&status.stdout).unwrap();
    assert_eq!(body["generation"], 2);
    let capabilities: Vec<&str> = body["capabilities"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    for name in ["client_ip", "ip_access", "cors", "route_filters"] {
        assert!(capabilities.contains(&name), "{name} in {capabilities:?}");
    }
    assert_eq!(body["last_reload"]["result"], "invalid");
}

#[test]
fn text_output_names_the_generation_and_the_last_reload() {
    let served = serve();
    let socket = served.socket.to_str().unwrap();
    let reload = run(&["reload", "--socket", socket]);
    assert_eq!(reload.status.code(), Some(0));
    let text = String::from_utf8_lossy(&reload.stdout);
    assert!(
        text.contains("reloaded: generation 2 (previous 1), configuration file unchanged"),
        "{text}"
    );
    let status = run(&["status", "--socket", socket]);
    let text = String::from_utf8_lossy(&status.stdout);
    assert!(text.contains("generation 2, ready true"), "{text}");
    assert!(text.contains("last reload: ok (admin)"), "{text}");
}

#[test]
fn an_unreachable_socket_exits_3() {
    let dir = private_dir();
    let out = run(&[
        "status",
        "--socket",
        dir.join("missing.sock").to_str().unwrap(),
    ]);
    assert_eq!(out.status.code(), Some(3));
    assert!(String::from_utf8_lossy(&out.stderr).contains("cannot connect"));
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn a_socket_the_user_may_not_open_exits_3_with_a_group_hint() {
    let dir = private_dir();
    let path = dir.join("admin.sock");
    let _listener = UnixListener::bind(&path).unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o000)).unwrap();
    let out = run(&["reload", "--socket", path.to_str().unwrap()]);
    let stderr = String::from_utf8_lossy(&out.stderr);
    // Root opens the socket regardless of its mode, and the fake never answers.
    if !stderr.contains("cannot connect") {
        let _ = std::fs::remove_dir_all(dir);
        return;
    }
    assert_eq!(out.status.code(), Some(3), "{stderr}");
    assert!(stderr.contains("group"), "{stderr}");
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn usage_errors_exit_2() {
    assert_eq!(run(&["reload"]).status.code(), Some(2));
    assert_eq!(run(&["status", "--socket"]).status.code(), Some(2));
    assert_eq!(
        run(&["status", "--socket", "/x", "--output", "xml"])
            .status
            .code(),
        Some(2)
    );
}

/// An admin socket that reads the request head, waits `delay`, then answers
/// with `status` and `body`. Returns the socket path; the thread serves one
/// connection.
fn fake_admin(dir: &Path, delay: Duration, status: &str, body: &str) -> PathBuf {
    let path = dir.join("fake.sock");
    let listener = UnixListener::bind(&path).unwrap();
    let reply = format!(
        "HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
        body.len()
    );
    std::thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut head = Vec::new();
        let mut byte = [0u8; 1];
        while !head.ends_with(b"\r\n\r\n") && stream.read_exact(&mut byte).is_ok() {
            head.push(byte[0]);
        }
        std::thread::sleep(delay);
        let _ = stream.write_all(reply.as_bytes());
    });
    path
}

#[test]
fn a_slow_reload_still_gets_its_answer() {
    // Longer than the admin socket's own 5 s timeouts, shorter than any wait a
    // test should make; the client's limit itself is unit-tested in
    // admin_client.rs.
    let dir = private_dir();
    let socket = fake_admin(
        &dir,
        Duration::from_secs(7),
        "200 OK",
        r#"{"generation":9,"previous":8,"changed":true,"warnings":[]}"#,
    );
    let out = run(&[
        "reload",
        "--socket",
        socket.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let body: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(body["generation"], 9);
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn http_statuses_map_to_exit_codes() {
    for (status, expected) in [
        ("409 Conflict", 1),
        ("422 Unprocessable Entity", 1),
        ("503 Service Unavailable", 3),
        ("404 Not Found", 3),
    ] {
        let dir = private_dir();
        let socket = fake_admin(
            &dir,
            Duration::ZERO,
            status,
            r#"{"code":"CONFIG_INVALID","title":"rejected","errors":[{"code":"X","pointer":"/a","message":"m"}]}"#,
        );
        let out = run(&["reload", "--socket", socket.to_str().unwrap()]);
        assert_eq!(out.status.code(), Some(expected), "{status}");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(stderr.contains("CONFIG_INVALID"), "{stderr}");
        assert!(stderr.contains("/a"), "{stderr}");
        let _ = std::fs::remove_dir_all(dir);
    }
}
