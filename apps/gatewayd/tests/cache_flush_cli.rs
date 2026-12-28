//! `POST /v1/cache/flush` against a real `gatewayd serve`: the counts of a
//! store that holds an entry, and the `cache_flushed` event on stderr.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

use serde_json::{Value, json};

fn example(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../examples/standalone")
        .join(name)
}

/// A fresh 0700 directory under /tmp: a macOS temp path is too long for an
/// AF_UNIX socket path.
fn private_dir() -> PathBuf {
    static COUNTER: AtomicU32 = AtomicU32::new(0);
    let dir = Path::new("/tmp").join(format!(
        "zaaf-flush-{}-{}",
        std::process::id(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir(&dir).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    dir
}

fn free_address() -> String {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .to_string()
}

/// An upstream that answers every request with a small cacheable body.
fn upstream() -> String {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap().to_string();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            std::thread::spawn(move || {
                let mut head = [0u8; 4096];
                let _ = stream.read(&mut head);
                let _ = stream.write_all(
                    b"HTTP/1.1 200 OK\r\ncontent-type: text/plain\r\ncache-control: max-age=60\r\ncontent-length: 5\r\nconnection: close\r\n\r\nhello",
                );
            });
        }
    });
    address
}

struct Gateway {
    child: Child,
    dir: PathBuf,
    socket: PathBuf,
    listener: String,
}

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Gateway {
    /// Starts `example` with its backend at `backend`; the process's stderr
    /// goes to a file in the directory.
    fn start(example_name: &str, backend: &str) -> Gateway {
        for _ in 0..5 {
            if let Some(gateway) = Self::try_start(example_name, backend) {
                return gateway;
            }
        }
        panic!("gatewayd never started");
    }

    fn try_start(example_name: &str, backend: &str) -> Option<Gateway> {
        let dir = private_dir();
        let socket = dir.join("admin.sock");
        let listener = free_address();
        let mut doc: Value =
            serde_json::from_slice(&std::fs::read(example(example_name)).unwrap()).unwrap();
        doc["spec"]["listeners"][0]["address"] = json!(listener);
        doc["spec"]["admin"]["socket_path"] = json!(socket.to_string_lossy());
        doc["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:0");
        doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!(backend);
        let config = dir.join("gateway.json");
        std::fs::write(&config, doc.to_string()).unwrap();
        let child = Command::new(env!("CARGO_BIN_EXE_gatewayd"))
            .args(["serve", "--config", config.to_str().unwrap()])
            .stdout(Stdio::null())
            .stderr(std::fs::File::create(dir.join("stderr.log")).unwrap())
            .spawn()
            .unwrap();
        let mut gateway = Gateway {
            child,
            dir,
            socket,
            listener,
        };
        let deadline = Instant::now() + Duration::from_secs(40);
        while Instant::now() < deadline {
            if gateway.child.try_wait().unwrap().is_some() {
                return None; // most likely the listener port was lost
            }
            if gateway.socket.exists() && gateway.admin("GET", "/health/ready", "").0 == 200 {
                return Some(gateway);
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        panic!("gatewayd did not become ready");
    }

    fn admin(&self, method: &str, path: &str, body: &str) -> (u16, Value) {
        let Ok(mut stream) = UnixStream::connect(&self.socket) else {
            return (0, Value::Null);
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(30)))
            .unwrap();
        let request = format!(
            "{method} {path} HTTP/1.1\r\nhost: admin\r\ncontent-length: {}\r\n\r\n{body}",
            body.len()
        );
        stream.write_all(request.as_bytes()).unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).unwrap();
        let (head, body) = reply.split_once("\r\n\r\n").unwrap();
        let status = head.split(' ').nth(1).unwrap().parse().unwrap();
        (status, serde_json::from_str(body).unwrap_or(Value::Null))
    }

    /// A GET through the gateway's own listener.
    fn get(&self, path: &str) -> String {
        let mut stream = TcpStream::connect(&self.listener).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(30)))
            .unwrap();
        write!(
            stream,
            "GET {path} HTTP/1.1\r\nhost: api.localhost\r\nconnection: close\r\n\r\n"
        )
        .unwrap();
        let mut reply = String::new();
        let _ = stream.read_to_string(&mut reply);
        reply
    }

    /// The `cache_flushed` events on stderr so far.
    fn flush_events(&self) -> Vec<Value> {
        std::fs::read_to_string(self.dir.join("stderr.log"))
            .unwrap()
            .lines()
            .filter_map(|line| serde_json::from_str::<Value>(line).ok())
            .filter(|event| event["event"] == "cache_flushed")
            .collect()
    }
}

fn until<T>(what: &str, mut probe: impl FnMut() -> Option<T>) -> T {
    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        if let Some(found) = probe() {
            return found;
        }
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn flushing_a_store_that_holds_an_entry_reports_it_and_logs_one_event() {
    let gateway = Gateway::start("gateway-cache.json", &upstream());
    let reply = gateway.get("/api/items");
    assert!(reply.starts_with("HTTP/1.1 200"), "{reply}");
    assert!(reply.ends_with("hello"), "{reply}");
    // The entry is committed when the fill ends, not when the client has it.
    until("the entry to be stored", || {
        let (_, status) = gateway.admin("GET", "/v1/status", "");
        (status["cache"]["entries"] == 1).then_some(())
    });
    let (_, status) = gateway.admin("GET", "/v1/status", "");
    assert_eq!(status["cache"]["routes"][0]["entries"], 1);

    let (code, body) = gateway.admin("POST", "/v1/cache/flush", r#"{"route_id":"echo-route"}"#);
    assert_eq!(code, 200, "{body}");
    assert_eq!(body["flushed_entries"], 1);
    assert!(body["flushed_bytes"].as_u64().unwrap() > 0, "{body}");
    assert_eq!(body["route_id"], "echo-route");

    let events = until("the event", || {
        let events = gateway.flush_events();
        (!events.is_empty()).then_some(events)
    });
    assert_eq!(events.len(), 1, "{events:?}");
    let event = &events[0];
    assert_eq!(event["level"], "info");
    assert_eq!(event["scope"], "route");
    assert_eq!(event["route_id"], "echo-route");
    assert_eq!(event["entries"], 1);
    assert_eq!(event["bytes"], body["flushed_bytes"]);
    // The event names no key and no request.
    let line = event.to_string();
    assert!(
        !line.contains("/api/items") && !line.contains("api.localhost"),
        "{line}"
    );

    // The entry is gone: the next request is a miss that fills again.
    until("the status to show an empty store", || {
        let (_, status) = gateway.admin("GET", "/v1/status", "");
        (status["cache"]["entries"] == 0).then_some(())
    });
}

#[test]
fn a_flush_of_nothing_is_logged_with_zero_counts_and_an_unknown_route_is_not() {
    // No route of this configuration caches.
    let gateway = Gateway::start("gateway-minimal.json", &upstream());
    let (code, body) = gateway.admin("POST", "/v1/cache/flush", "{}");
    assert_eq!(code, 200);
    assert_eq!(
        body,
        json!({ "flushed_entries": 0, "flushed_bytes": 0, "route_id": null })
    );
    let events = until("the event", || {
        let events = gateway.flush_events();
        (!events.is_empty()).then_some(events)
    });
    assert_eq!(events.len(), 1, "{events:?}");
    assert_eq!(events[0]["scope"], "store");
    assert_eq!(events[0]["route_id"], Value::Null);
    assert_eq!(events[0]["entries"], 0);
    assert_eq!(events[0]["bytes"], 0);

    let (code, _) = gateway.admin("POST", "/v1/cache/flush", r#"{"route_id":"nope"}"#);
    assert_eq!(code, 404);
    // Stderr is written by the gateway before it answers, so one more look is enough.
    assert_eq!(gateway.flush_events().len(), 1);
}
