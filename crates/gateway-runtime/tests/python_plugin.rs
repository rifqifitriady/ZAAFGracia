//! Integration tests against the Python fake plugin server
//! (`tests/integration/plugin_servers.py`). Needs `$ZAAF_INTEROP_PYTHON`, a
//! Python with `grpcio` (rust.yml points it at the end-to-end venv); ignored
//! by a plain `cargo test`, run with `--ignored`.

#![allow(dead_code)] // the helpers are shared by tests added in later tasks

use std::error::Error as _;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

use gateway_runtime::python_plugin::plugin_proto::plugin_service_client::PluginServiceClient;
use gateway_runtime::python_plugin::plugin_proto::{DescribeRequest, ExecuteRequest, Phase};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use tokio::net::UnixStream;
use tonic::codegen::http::Uri;
use tonic::transport::{Channel, Endpoint};
use tonic::{Code, Request};

static COUNTER: AtomicUsize = AtomicUsize::new(0);

/// The fake plugin server as a child process.
pub struct Fake {
    child: Child,
    stdin: ChildStdin,
    events: Receiver<Value>,
    pub dir: PathBuf,
    pub socket: PathBuf,
    extra: Vec<String>,
}

impl Fake {
    /// Starts the fake; `extra` are additional CLI arguments.
    pub fn start(extra: &[&str]) -> Fake {
        // Short and private: a unix socket path is limited to 104 bytes.
        let dir = PathBuf::from(format!(
            "/tmp/zaaf-py-{}-{}",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::DirBuilder::new().mode(0o750).create(&dir).unwrap();
        let socket = dir.join("enrich.sock");
        let extra: Vec<String> = extra.iter().map(|s| s.to_string()).collect();
        let (child, stdin, events) = Self::spawn(&socket, &extra);
        let fake = Fake {
            child,
            stdin,
            events,
            dir,
            socket,
            extra,
        };
        fake.wait("listening", 10);
        fake
    }

    fn spawn(socket: &Path, extra: &[String]) -> (Child, ChildStdin, Receiver<Value>) {
        let python = std::env::var("ZAAF_INTEROP_PYTHON")
            .expect("ZAAF_INTEROP_PYTHON points at a Python with grpcio");
        let script = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../tests/integration/plugin_servers.py"
        );
        let mut child = Command::new(python)
            .arg(script)
            .arg("--socket")
            .arg(socket)
            .args(extra)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("the fake plugin server starts");
        let stdin = child.stdin.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (tx, events) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if let Ok(value) = serde_json::from_str::<Value>(&line) {
                    let _ = tx.send(value);
                }
            }
        });
        (child, stdin, events)
    }

    /// Kills the server and starts a new one on the same socket path.
    pub fn restart(&mut self) {
        self.kill();
        let (child, stdin, events) = Self::spawn(&self.socket, &self.extra);
        self.child = child;
        self.stdin = stdin;
        self.events = events;
        self.wait("listening", 10);
    }

    /// Kills the server process without a goodbye.
    pub fn kill(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }

    /// Sends one stdin command (see the fake's module docs).
    pub fn say(&mut self, line: &str) {
        writeln!(self.stdin, "{line}").unwrap();
        self.stdin.flush().unwrap();
    }

    /// The next event of this kind within `secs` seconds; panics otherwise.
    pub fn wait(&self, kind: &str, secs: u64) -> Value {
        let end = Instant::now() + Duration::from_secs(secs);
        loop {
            let left = end.saturating_duration_since(Instant::now());
            match self.events.recv_timeout(left) {
                Ok(event) if event["event"] == kind => return event,
                Ok(_) => {}
                Err(_) => panic!("no {kind} event within {secs}s"),
            }
        }
    }

    /// True when an event of this kind arrives within `millis` milliseconds.
    pub fn sees(&self, kind: &str, millis: u64) -> bool {
        let end = Instant::now() + Duration::from_millis(millis);
        loop {
            let left = end.saturating_duration_since(Instant::now());
            match self.events.recv_timeout(left) {
                Ok(event) if event["event"] == kind => return true,
                Ok(_) => {}
                Err(_) => return false,
            }
        }
    }
}

impl Drop for Fake {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// A channel over one connection to `fake`, without the C4b client.
async fn raw_channel(fake: &Fake) -> Channel {
    let path = fake.socket.clone();
    Endpoint::from_static("http://plugin.invalid")
        .connect_with_connector(tower::service_fn(move |_: Uri| {
            let path = path.clone();
            async move { Ok::<_, std::io::Error>(TokioIo::new(UnixStream::connect(path).await?)) }
        }))
        .await
        .expect("the fake accepts a connection")
}

fn execute_request() -> ExecuteRequest {
    ExecuteRequest {
        sdk_version: "gateway.python/v1".into(),
        request_id: "r1".into(),
        route_id: "route".into(),
        plugin_id: "enrich".into(),
        phase: Phase::BeforeUpstream as i32,
        method: "GET".into(),
        path: "/".into(),
        ..ExecuteRequest::default()
    }
}

// Spike: the facts the C4b client is built on. If one fails, fix the cited
// assumption in the plan before going on.

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_describe_over_a_unix_socket() {
    let fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    let reply = client
        .describe(DescribeRequest {})
        .await
        .unwrap()
        .into_inner();
    assert_eq!(reply.protocol_version, "gateway.plugin/v1");
    assert_eq!(reply.plugins[0].name, "enrich");
    assert_eq!(reply.plugins[0].sdk_version, "gateway.python/v1");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_the_grpc_timeout_reaches_the_server_and_expires() {
    let mut fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    fake.say("mode slow 800");
    let mut request = Request::new(execute_request());
    request.set_timeout(Duration::from_millis(50));
    let started = Instant::now();
    let status = client.execute(request).await.unwrap_err();
    // tonic enforces `grpc-timeout` itself; which code it reports is recorded
    // here and handled by `error::map_status` (the local timer is the
    // authority, so this only has to not hang).
    assert!(
        matches!(status.code(), Code::DeadlineExceeded | Code::Cancelled),
        "{status:?}"
    );
    assert!(started.elapsed() < Duration::from_millis(400));
    let event = fake.wait("execute", 5);
    assert!(
        event["time_remaining_ms"].as_i64().unwrap() <= 50,
        "{event}"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_dropping_a_call_cancels_it_on_the_server() {
    let mut fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    fake.say("mode hang");
    let call = tokio::spawn(async move { client.execute(Request::new(execute_request())).await });
    fake.wait("execute", 5);
    call.abort();
    fake.wait("cancelled", 5);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_status_shapes_decide_the_transport_predicate() {
    let mut fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    // An application status has no source.
    fake.say("mode status INTERNAL");
    let status = client
        .execute(Request::new(execute_request()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::Internal);
    assert!(status.source().is_none(), "{status:?}");
    // A reply that does not decode is Internal without a source.
    fake.say("mode garbage");
    let status = client
        .execute(Request::new(execute_request()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::Internal);
    assert!(status.source().is_none(), "{status:?}");
    // A server that went away is a transport error: a source is present.
    fake.say("quit");
    std::thread::sleep(Duration::from_millis(500));
    let status = client
        .execute(Request::new(execute_request()))
        .await
        .unwrap_err();
    assert!(status.source().is_some(), "{status:?}");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_the_decoding_limit_bounds_the_response() {
    let mut fake = Fake::start(&[]);
    let mut client =
        PluginServiceClient::new(raw_channel(&fake).await).max_decoding_message_size(1024);
    fake.say("mode oversize 40000");
    let status = client
        .execute(Request::new(execute_request()))
        .await
        .unwrap_err();
    assert_ne!(status.code(), Code::Ok);
    assert!(status.source().is_none(), "{status:?}");
}
