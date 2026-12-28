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
use std::sync::mpsc::{Receiver, RecvTimeoutError, channel};
use std::time::{Duration, Instant};

use gateway_config::{
    CompileContext, CompiledConfig, CompiledPluginServer, CompiledPythonPlugin, FailureMode,
    compile_config, parse_config,
};
use gateway_runtime::PythonSet;
use gateway_runtime::python_plugin::circuit::State;
use gateway_runtime::python_plugin::client::{PythonPluginClient, VerifyError};
use gateway_runtime::python_plugin::describe::Bound;
use gateway_runtime::python_plugin::error::{CallError, map_status};
use gateway_runtime::python_plugin::output::Decision;
use gateway_runtime::python_plugin::plugin_proto::plugin_service_client::PluginServiceClient;
use gateway_runtime::python_plugin::plugin_proto::{DescribeRequest, ExecuteRequest, Phase};
use gateway_runtime::python_plugin::request::build_request;
use gateway_runtime::python_plugin::socket;
use gateway_telemetry::PluginError;
use hyper_util::rt::TokioIo;
use serde_json::{Value, json};
use tokio::net::UnixStream;
use tonic::codegen::http::Uri;
use tonic::transport::{Channel, Endpoint};
use tonic::{Code, ConnectError, Request, Status, TimeoutExpired};

static COUNTER: AtomicUsize = AtomicUsize::new(0);

/// The fake plugin server as a child process.
pub struct Fake {
    child: Child,
    stdin: ChildStdin,
    events: Receiver<Value>,
    acks: Receiver<Value>,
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
        let (child, stdin, events, acks) = Self::spawn(&socket, &extra);
        let fake = Fake {
            child,
            stdin,
            events,
            acks,
            dir,
            socket,
            extra,
        };
        fake.wait("listening", 10);
        fake
    }

    #[allow(clippy::type_complexity)]
    fn spawn(
        socket: &Path,
        extra: &[String],
    ) -> (Child, ChildStdin, Receiver<Value>, Receiver<Value>) {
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
        let (ack_tx, acks) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if let Ok(value) = serde_json::from_str::<Value>(&line) {
                    // Command acknowledgements travel apart from the events,
                    // so waiting for one never swallows an event.
                    let queue = if value["event"] == "ok" { &ack_tx } else { &tx };
                    let _ = queue.send(value);
                }
            }
        });
        (child, stdin, events, acks)
    }

    /// Kills the server and starts a new one on the same socket path.
    pub fn restart(&mut self) {
        self.kill();
        let (child, stdin, events, acks) = Self::spawn(&self.socket, &self.extra);
        self.child = child;
        self.stdin = stdin;
        self.events = events;
        self.acks = acks;
        self.wait("listening", 10);
    }

    /// Kills the server process without a goodbye.
    pub fn kill(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }

    /// Sends one stdin command (see the fake's module docs) and returns once
    /// the fake has acknowledged that it took effect. `quit` is not
    /// acknowledged; follow it with `wait_exit`.
    pub fn say(&mut self, line: &str) {
        writeln!(self.stdin, "{line}").unwrap();
        self.stdin.flush().unwrap();
        if line.split(' ').next() != Some("quit") {
            match self.acks.recv_timeout(Duration::from_secs(5)) {
                Ok(ack) => assert_eq!(ack["command"], line.split(' ').next().unwrap(), "{ack}"),
                Err(error) => panic!("no acknowledgement of `{line}` within 5s: {error:?}"),
            }
        }
    }

    /// Waits up to `secs` seconds for the server process to end.
    pub fn wait_exit(&mut self, secs: u64) {
        let end = Instant::now() + Duration::from_secs(secs);
        while self.child.try_wait().unwrap().is_none() {
            assert!(Instant::now() < end, "the fake did not exit within {secs}s");
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    /// The next event of this kind within `secs` seconds. Events of other
    /// kinds that arrive first are skipped (a test asks for the one it cares
    /// about, and the fake also reports `describe` and `execute` events on
    /// the way); they are listed in the panic message when none matches.
    pub fn wait(&self, kind: &str, secs: u64) -> Value {
        let end = Instant::now() + Duration::from_secs(secs);
        let mut skipped = Vec::new();
        loop {
            let left = end.saturating_duration_since(Instant::now());
            match self.events.recv_timeout(left) {
                Ok(event) if event["event"] == kind => return event,
                Ok(event) => skipped.push(event),
                Err(RecvTimeoutError::Timeout) => {
                    panic!("no {kind} event within {secs}s; skipped: {skipped:?}")
                }
                Err(RecvTimeoutError::Disconnected) => {
                    panic!("the fake closed its output before a {kind} event; skipped: {skipped:?}")
                }
            }
        }
    }

    /// True when an event of this kind arrives within `millis` milliseconds
    /// (other kinds are skipped, as in `wait`).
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

/// True when `status`'s source chain holds an error of type `E`.
fn chain_has<E: std::error::Error + 'static>(status: &Status) -> bool {
    let mut next: Option<&(dyn std::error::Error + 'static)> = status.source();
    while let Some(error) = next {
        if error.is::<E>() {
            return true;
        }
        next = error.source();
    }
    false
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
    // Both sides hold the same 50 ms deadline, so either can end the call.
    // Usually tonic's own timer fires first and reports Cancelled with the
    // message "Timeout expired" and a source holding `TimeoutExpired`. On a
    // busy runner the server's DeadlineExceeded reply can arrive first. Both
    // shapes must be classified as a timeout; a tonic upgrade that changes
    // the client-side shape fails here.
    match status.code() {
        Code::Cancelled => {
            assert_eq!(status.message(), "Timeout expired", "{status:?}");
            assert!(chain_has::<TimeoutExpired>(&status), "{status:?}");
        }
        Code::DeadlineExceeded => {}
        other => panic!("expected a timeout, got {other:?}: {status:?}"),
    }
    assert_eq!(map_status(&status), CallError::TIMEOUT, "{status:?}");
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
    // A server that went away is a transport error: Unavailable, with a
    // connection error in the source chain (no longer a timeout).
    fake.say("quit");
    fake.wait_exit(5);
    let status = client
        .execute(Request::new(execute_request()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::Unavailable, "{status:?}");
    assert!(chain_has::<ConnectError>(&status), "{status:?}");
    assert!(!chain_has::<TimeoutExpired>(&status), "{status:?}");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_the_decoding_limit_bounds_the_response() {
    let mut fake = Fake::start(&[]);
    let mut client =
        PluginServiceClient::new(raw_channel(&fake).await).max_decoding_message_size(1024);
    // Positive control: a reply under the limit goes through.
    fake.say("mode oversize 100");
    client
        .execute(Request::new(execute_request()))
        .await
        .expect("a reply under the limit is decoded");
    fake.say("mode oversize 40000");
    let status = client
        .execute(Request::new(execute_request()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::OutOfRange, "{status:?}");
    assert!(status.source().is_none(), "{status:?}");
}

/// The default server definition for `fake`.
fn server_def(fake: &Fake) -> CompiledPluginServer {
    CompiledPluginServer {
        id: "enrich".into(),
        socket_path: fake.socket.to_string_lossy().into_owned(),
        max_in_flight: 64,
        queue_capacity: 128,
        queue_timeout_ms: 5,
        max_request_bytes: 32768,
        max_response_bytes: 16384,
        connect_timeout_ms: 200,
        circuit_failure_threshold: 5,
        circuit_open_ms: 10000,
        peer_uid: None,
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_channel_reaches_the_fake_and_reports_its_death() {
    let mut fake = Fake::start(&[]);
    let stream = socket::open(&server_def(&fake)).await.unwrap();
    let (channel, closed) = socket::channel(stream, Duration::from_secs(1))
        .await
        .unwrap();
    let mut client = PluginServiceClient::new(channel);
    let reply = client
        .describe(DescribeRequest {})
        .await
        .unwrap()
        .into_inner();
    assert_eq!(reply.protocol_version, "gateway.plugin/v1");
    fake.say("quit");
    tokio::time::timeout(Duration::from_secs(5), closed)
        .await
        .expect("the close signal fires when the server exits")
        .unwrap();
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_socket_with_world_access_is_refused_before_any_byte_is_sent() {
    let mut fake = Fake::start(&["--chmod", "666"]);
    fake.say("mode ok");
    assert_eq!(
        socket::open(&server_def(&fake)).await.unwrap_err(),
        socket::Fault::Unsafe
    );
    assert!(!fake.sees("describe", 300));
}

fn binding(plugin: &str, config: &str) -> CompiledPythonPlugin {
    CompiledPythonPlugin {
        id: "enrich-binding".into(),
        server: "enrich".into(),
        server_index: 0,
        plugin: plugin.into(),
        config_json: config.as_bytes().to_vec(),
        input_headers: vec!["x-user".into()],
        owned_headers: vec!["x-tier".into(), "x-extra".into()],
        deadline_ms: 200,
        failure_mode: FailureMode::Closed,
        allow_reject: false,
    }
}

/// Polls `check` every 20 ms for up to `secs` seconds. The bound is generous
/// on purpose: a loaded machine slows the child process, and the tests only
/// need the condition to come true, not to come true quickly.
async fn until(secs: u64, mut check: impl FnMut() -> bool) -> bool {
    let end = Instant::now() + Duration::from_secs(secs);
    while Instant::now() < end {
        if check() {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    false
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_client_connects_and_verifies_the_bound_entries() {
    let fake = Fake::start(&[]);
    let client = PythonPluginClient::start(server_def(&fake));
    let b = binding("enrich", "{}");
    client
        .verify(
            &[Bound {
                spec_index: 0,
                binding: &b,
            }],
            Duration::from_secs(5),
        )
        .await
        .unwrap();
    let status = client.status();
    assert_eq!(
        (status.state, status.up, status.reconnects),
        ("connected", true, 0)
    );
    assert!(status.connected_at_ms.is_some());
    assert_eq!(status.last_error_code, None);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_plugin_the_server_does_not_list_is_invalid() {
    let fake = Fake::start(&[]);
    let client = PythonPluginClient::start(server_def(&fake));
    let b = binding("absent", "{}");
    match client
        .verify(
            &[Bound {
                spec_index: 3,
                binding: &b,
            }],
            Duration::from_secs(5),
        )
        .await
    {
        Err(VerifyError::Invalid(problems)) => {
            assert_eq!(
                (problems[0].code, problems[0].pointer.as_str()),
                ("PLUGIN_INVALID", "/spec/plugins/3/plugin")
            );
        }
        other => panic!("{other:?}"),
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn another_protocol_is_incompatible() {
    let mut fake = Fake::start(&[]);
    // `say` returns once the fake has taken the command.
    fake.say("describe_protocol gateway.plugin/v9");
    let client = PythonPluginClient::start(server_def(&fake));
    let b = binding("enrich", "{}");
    assert!(matches!(
        client
            .verify(
                &[Bound {
                    spec_index: 0,
                    binding: &b
                }],
                Duration::from_secs(5)
            )
            .await,
        Err(VerifyError::Invalid(_))
    ));
    assert_eq!(client.status().state, "incompatible");
    assert_eq!(client.status().last_error_code, Some("incompatible"));
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_socket_nobody_listens_on_is_unavailable_and_an_unsafe_one_is_unsafe() {
    let fake = Fake::start(&[]);
    let mut def = server_def(&fake);
    def.socket_path = fake.dir.join("absent.sock").to_string_lossy().into_owned();
    let client = PythonPluginClient::start(def);
    let b = binding("enrich", "{}");
    let bound = [Bound {
        spec_index: 0,
        binding: &b,
    }];
    assert!(matches!(
        client.verify(&bound, Duration::from_secs(5)).await,
        Err(VerifyError::Unavailable(socket::Fault::Unreachable))
    ));
    let unsafe_fake = Fake::start(&["--chmod", "666"]);
    let client = PythonPluginClient::start(server_def(&unsafe_fake));
    assert!(matches!(
        client.verify(&bound, Duration::from_secs(5)).await,
        Err(VerifyError::Unavailable(socket::Fault::Unsafe))
    ));
    assert_eq!(client.status().state, "unsafe");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_describe_the_server_fails_is_unavailable() {
    let mut fake = Fake::start(&[]);
    fake.say("describe_fail");
    let client = PythonPluginClient::start(server_def(&fake));
    let b = binding("enrich", "{}");
    assert!(matches!(
        client
            .verify(
                &[Bound {
                    spec_index: 0,
                    binding: &b
                }],
                Duration::from_secs(5)
            )
            .await,
        Err(VerifyError::Unavailable(socket::Fault::Unreachable))
    ));
    assert!(!client.status().up);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_client_notices_a_dead_server_and_reconnects_to_a_new_one() {
    let mut fake = Fake::start(&[]);
    let client = PythonPluginClient::start(server_def(&fake));
    assert!(until(10, || client.status().up).await);
    fake.kill();
    assert!(
        until(10, || !client.status().up).await,
        "the close is noticed"
    );
    assert_eq!(client.status().last_error_code, Some("unreachable"));
    fake.restart();
    assert!(
        until(30, || client.status().up).await,
        "the client reconnects"
    );
    assert_eq!(client.status().reconnects, 1);
}

/// A server that accepts the connection and never says a word. The HTTP/2
/// setup of the channel does not wait for the server, so this only shows at
/// `Describe`; it needs no Python.
#[tokio::test(flavor = "multi_thread")]
async fn a_server_that_accepts_and_never_speaks_times_out_the_handshake() {
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::net::UnixListener;

    let dir = PathBuf::from(format!(
        "/tmp/zaaf-py-mute-{}-{}",
        std::process::id(),
        COUNTER.fetch_add(1, Ordering::Relaxed)
    ));
    std::fs::DirBuilder::new().mode(0o750).create(&dir).unwrap();
    let path = dir.join("mute.sock");
    let listener = UnixListener::bind(&path).unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o660)).unwrap();
    // Accepts and keeps the connections open without reading or writing; the
    // thread ends with the process.
    std::thread::spawn(move || {
        let mut streams = Vec::new();
        while let Ok((stream, _)) = listener.accept() {
            streams.push(stream);
        }
    });
    let def = CompiledPluginServer {
        id: "mute".into(),
        socket_path: path.to_string_lossy().into_owned(),
        max_in_flight: 4,
        queue_capacity: 4,
        queue_timeout_ms: 5,
        max_request_bytes: 32768,
        max_response_bytes: 16384,
        connect_timeout_ms: 200,
        circuit_failure_threshold: 5,
        circuit_open_ms: 10000,
        peer_uid: None,
    };
    let client = PythonPluginClient::start(def);
    let b = binding("enrich", "{}");
    // Generous limit: the 1 s handshake budget ends the attempt, not this.
    let started = Instant::now();
    let result = client
        .verify(
            &[Bound {
                spec_index: 0,
                binding: &b,
            }],
            Duration::from_secs(20),
        )
        .await;
    assert!(
        matches!(
            result,
            Err(VerifyError::Unavailable(socket::Fault::TimedOut))
        ),
        "{result:?}"
    );
    // About one second: the budget, not the 20 s the caller was willing to
    // wait. The upper bound leaves room for a loaded machine, and is far
    // below a budget that grew, or a Describe that waited for the server.
    let took = started.elapsed();
    assert!(took >= Duration::from_millis(900), "{took:?}");
    assert!(took < Duration::from_millis(3500), "{took:?}");
    assert_eq!(client.status().last_error_code, Some("timeout"));
    assert_eq!(client.status().state, "connecting");
    drop(client);
    let _ = std::fs::remove_dir_all(&dir);
}

/// One call of `b` with a fixed request: GET /, header `x-user: 42`.
async fn run(
    client: &PythonPluginClient,
    b: &CompiledPythonPlugin,
    route_left: Option<Duration>,
) -> Result<Decision, CallError> {
    let request = build_request(
        b,
        32768,
        "route",
        "rid-1",
        "GET",
        "/",
        [("x-user", "42")].into_iter(),
    )?;
    client.call(b, request, route_left).await.result
}

fn started(fake: &Fake, tweak: impl FnOnce(&mut CompiledPluginServer)) -> PythonPluginClient {
    let mut def = server_def(fake);
    tweak(&mut def);
    PythonPluginClient::start(def)
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_call_sends_the_request_and_returns_validated_mutations() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |_| {});
    let b = binding("enrich", r#"{"k":1}"#);
    assert!(until(5, || client.status().up).await);
    fake.say(r#"mutate [{"op": "set", "name": "x-tier", "values": ["gold"]}]"#);
    let Decision::Continue(mutations) = run(&client, &b, None).await.unwrap() else {
        panic!("expected continue")
    };
    assert_eq!(
        (mutations[0].name.as_str(), mutations[0].values.as_slice()),
        ("x-tier", ["gold".to_string()].as_slice())
    );
    let event = fake.wait("execute", 5);
    assert_eq!(event["plugin_id"], "enrich");
    assert_eq!(event["route_id"], "route");
    assert_eq!(event["request_id"], "rid-1");
    assert_eq!(event["path"], "/");
    assert_eq!(event["headers"], serde_json::json!({ "x-user": ["42"] }));
    assert_eq!(event["config"], serde_json::json!({ "k": 1 }));
    assert_eq!(event["remaining_timeout_ms"], 199);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_slow_plugin_times_out_within_the_deadline_and_is_cancelled() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |_| {});
    let mut b = binding("enrich", "{}");
    b.deadline_ms = 100;
    assert!(until(5, || client.status().up).await);
    fake.say("mode slow 2000");
    let began = Instant::now();
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::TIMEOUT
    );
    assert!(
        began.elapsed() < Duration::from_millis(250),
        "{:?}",
        began.elapsed()
    );
    fake.wait("cancelled", 5);
    // The route's own deadline caps the budget.
    let began = Instant::now();
    assert_eq!(
        run(&client, &b, Some(Duration::from_millis(30)))
            .await
            .unwrap_err(),
        CallError::TIMEOUT
    );
    assert!(
        began.elapsed() < Duration::from_millis(80),
        "{:?}",
        began.elapsed()
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn counted_failures_open_the_circuit_and_a_probe_closes_it() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| {
        d.circuit_failure_threshold = 2;
        d.circuit_open_ms = 300;
    });
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode status INTERNAL");
    for _ in 0..2 {
        assert_eq!(
            run(&client, &b, None).await.unwrap_err().error,
            PluginError::GrpcInternal
        );
    }
    assert_eq!(client.status().circuit, State::Open);
    assert_eq!(client.status().circuit_opens, 1);
    // Open: fails at once and sends nothing.
    let began = Instant::now();
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::UNAVAILABLE
    );
    assert!(began.elapsed() < Duration::from_millis(20));
    fake.say("mode ok");
    // After open_ms the background Describe closes it.
    assert!(until(5, || client.status().circuit == State::Closed).await);
    assert!(run(&client, &b, None).await.is_ok());
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_full_server_refuses_at_once_and_resource_exhausted_is_not_counted() {
    let mut fake = Fake::start(&[]);
    let client = std::sync::Arc::new(started(&fake, |d| {
        d.max_in_flight = 1;
        d.queue_capacity = 0;
        d.circuit_failure_threshold = 1;
    }));
    let mut b = binding("enrich", "{}");
    // Longer than the fake's delay: the first call must finish, not time out.
    b.deadline_ms = 2000;
    assert!(until(5, || client.status().up).await);
    fake.say("mode slow 400");
    let first = {
        let (client, b) = (client.clone(), b.clone());
        tokio::spawn(async move { run(&client, &b, None).await })
    };
    fake.wait("execute", 5);
    assert_eq!(client.status().in_flight, 1);
    let began = Instant::now();
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::OVERLOADED
    );
    assert!(began.elapsed() < Duration::from_millis(50));
    assert!(first.await.unwrap().is_ok());
    assert_eq!(client.status().in_flight, 0);
    // A server that answers RESOURCE_EXHAUSTED is overloaded, not broken.
    fake.say("mode exhausted");
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::OVERLOADED
    );
    assert_eq!(client.status().circuit, State::Closed);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn dropping_the_call_cancels_it_and_frees_the_slot() {
    let mut fake = Fake::start(&[]);
    let client = std::sync::Arc::new(started(&fake, |_| {}));
    let mut b = binding("enrich", "{}");
    // Far longer than the waits below: only the drop can end this call early.
    b.deadline_ms = 10_000;
    assert!(until(5, || client.status().up).await);
    fake.say("mode hang");
    let call = {
        let (client, b) = (client.clone(), b.clone());
        tokio::spawn(async move { run(&client, &b, None).await })
    };
    fake.wait("execute", 5);
    assert_eq!(client.status().in_flight, 1);
    call.abort();
    fake.wait("cancelled", 3);
    assert!(until(3, || client.status().in_flight == 0).await);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_oversize_reply_and_a_dead_server_are_mapped() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| d.max_response_bytes = 1024);
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode oversize 40000");
    let e = run(&client, &b, None).await.unwrap_err();
    assert_eq!(
        (e.code, e.error, e.counted),
        ("plugin_failed", PluginError::GrpcOther, false)
    );
    fake.kill();
    assert!(until(5, || !client.status().up).await);
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::UNAVAILABLE
    );
}

/// The circuit opens on a server that was killed (a call with no connection
/// counts), and closes by itself once a new server answers the probe over the
/// reconnected channel. Nothing here sends a request to heal it.
#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_restarted_server_closes_the_circuit_through_the_probe() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| {
        d.circuit_failure_threshold = 2;
        d.circuit_open_ms = 100;
    });
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.kill();
    assert!(until(5, || !client.status().up).await);
    // Calls against the dead server are counted failures until it opens.
    let mut opened = false;
    for _ in 0..4 {
        assert_eq!(
            run(&client, &b, None).await.unwrap_err(),
            CallError::UNAVAILABLE
        );
        if client.status().circuit != State::Closed {
            opened = true;
            break;
        }
    }
    assert!(opened, "{:?}", client.status());
    assert_eq!(client.status().circuit_opens, 1);
    fake.restart();
    // The manager reconnects with backoff, then a probe on the live channel
    // closes the circuit; poll with a generous bound.
    assert!(until(20, || client.status().circuit == State::Closed).await);
    assert!(client.status().up);
    assert_eq!(client.status().circuit_opens, 1);
    assert!(run(&client, &b, None).await.is_ok());
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_route_time_caps_the_budget_the_plugin_is_told() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |_| {});
    let mut b = binding("enrich", "{}");
    b.deadline_ms = 1000;
    assert!(until(5, || client.status().up).await);
    fake.say("mode ok");
    // A route with 100 ms left: the plugin hears less than that, not 999.
    assert!(
        run(&client, &b, Some(Duration::from_millis(100)))
            .await
            .is_ok()
    );
    let told = fake.wait("execute", 5)["remaining_timeout_ms"]
        .as_u64()
        .unwrap();
    assert!((1..=99).contains(&told), "{told}");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_spent_route_sends_nothing_and_does_not_count_against_the_server() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| d.circuit_failure_threshold = 1);
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode ok");
    for _ in 0..3 {
        let began = Instant::now();
        assert_eq!(
            run(&client, &b, Some(Duration::ZERO)).await.unwrap_err(),
            CallError::ROUTE_TIMEOUT
        );
        assert!(began.elapsed() < Duration::from_millis(50));
    }
    assert!(!fake.sees("execute", 200));
    assert_eq!(client.status().circuit, State::Closed);
    assert!(run(&client, &b, None).await.is_ok());
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_queued_call_runs_with_the_budget_left_after_its_wait() {
    let mut fake = Fake::start(&[]);
    let client = std::sync::Arc::new(started(&fake, |d| {
        d.max_in_flight = 1;
        d.queue_capacity = 1;
        d.queue_timeout_ms = 1000;
    }));
    let mut b = binding("enrich", "{}");
    b.deadline_ms = 2000;
    assert!(until(5, || client.status().up).await);
    fake.say("mode slow 300");
    let calls: Vec<_> = (0..2)
        .map(|_| {
            let (client, b) = (client.clone(), b.clone());
            tokio::spawn(async move { run(&client, &b, Some(Duration::from_millis(1500))).await })
        })
        .collect();
    for call in calls {
        assert!(call.await.unwrap().is_ok());
    }
    let first = fake.wait("execute", 5)["remaining_timeout_ms"]
        .as_u64()
        .unwrap();
    let second = fake.wait("execute", 5)["remaining_timeout_ms"]
        .as_u64()
        .unwrap();
    // The first had the route's 1500 ms; the second waited at least the
    // 300 ms the first one took, so it has at most 1200 ms.
    assert!((1000..=1499).contains(&first), "{first}");
    assert!((1..=1200).contains(&second), "{second}");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_call_record_runs_from_the_gate_and_only_for_an_admitted_call() {
    let mut fake = Fake::start(&[]);
    let client = std::sync::Arc::new(started(&fake, |d| {
        d.max_in_flight = 1;
        d.queue_capacity = 1;
        d.queue_timeout_ms = 1000;
    }));
    let mut b = binding("enrich", "{}");
    b.deadline_ms = 2000;
    assert!(until(5, || client.status().up).await);
    fake.say("mode slow 300");
    let call = |client: std::sync::Arc<PythonPluginClient>, b: CompiledPythonPlugin| async move {
        let request =
            build_request(&b, 32768, "route", "rid-1", "GET", "/", std::iter::empty()).unwrap();
        client.call(&b, request, None).await
    };
    let first = tokio::spawn(call(client.clone(), b.clone()));
    tokio::time::sleep(Duration::from_millis(50)).await;
    let second = tokio::spawn(call(client.clone(), b.clone()));
    let (first, second) = (first.await.unwrap(), second.await.unwrap());
    assert!(first.result.is_ok() && second.result.is_ok());
    // The second call waited for the first one's slot (about 250 ms) and
    // then ran for 300 ms: its record includes the wait.
    let (first, second) = (first.took.unwrap(), second.took.unwrap());
    assert!(first >= Duration::from_millis(280), "{first:?}");
    assert!(second >= Duration::from_millis(500), "{second:?}");
    // A queue that is full refuses at once and is not a call.
    fake.say("mode slow 600");
    let held = tokio::spawn(call(client.clone(), b.clone()));
    tokio::time::sleep(Duration::from_millis(50)).await;
    let queued = tokio::spawn(call(client.clone(), b.clone()));
    tokio::time::sleep(Duration::from_millis(50)).await;
    let refused = call(client.clone(), b.clone()).await;
    assert_eq!(refused.result.unwrap_err(), CallError::OVERLOADED);
    assert!(refused.took.is_none());
    held.abort();
    queued.abort();
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_uncounted_failure_between_counted_ones_does_not_reset_the_count() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| d.circuit_failure_threshold = 2);
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode status INTERNAL");
    assert_eq!(
        run(&client, &b, None).await.unwrap_err().error,
        PluginError::GrpcInternal
    );
    fake.say("mode exhausted");
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::OVERLOADED
    );
    assert_eq!(client.status().circuit, State::Closed);
    fake.say("mode status INTERNAL");
    assert_eq!(
        run(&client, &b, None).await.unwrap_err().error,
        PluginError::GrpcInternal
    );
    assert_eq!(client.status().circuit, State::Open);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_invalid_answer_between_counted_failures_does_not_reset_the_count() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| d.circuit_failure_threshold = 2);
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode status INTERNAL");
    assert_eq!(
        run(&client, &b, None).await.unwrap_err().error,
        PluginError::GrpcInternal
    );
    // The server answers, but with a header the binding does not own, and
    // then with nothing at all: neither counts and neither resets.
    fake.say("mode ok");
    fake.say(r#"mutate [{"op": "set", "name": "x-other", "values": ["1"]}]"#);
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::NOT_OWNED
    );
    fake.say("mode empty");
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::EMPTY_RESPONSE
    );
    assert_eq!(client.status().circuit, State::Closed);
    fake.say("mode status INTERNAL");
    assert_eq!(
        run(&client, &b, None).await.unwrap_err().error,
        PluginError::GrpcInternal
    );
    assert_eq!(client.status().circuit, State::Open);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_invalid_answer_does_not_reset_a_count_of_one() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| d.circuit_failure_threshold = 2);
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode status INTERNAL");
    assert!(run(&client, &b, None).await.is_err());
    fake.say("mode ok");
    fake.say(r#"mutate [{"op": "set", "name": "host", "values": ["1"]}]"#);
    assert_eq!(
        run(&client, &b, None).await.unwrap_err(),
        CallError::PROTECTED_HEADER
    );
    fake.say("mode status INTERNAL");
    assert!(run(&client, &b, None).await.is_err());
    assert_eq!(client.status().circuit, State::Open);
}

/// `gateway-python.json` with the `enrich` server on `socket`, then `tweak`.
fn python_config(socket: &str, tweak: impl FnOnce(&mut Value)) -> CompiledConfig {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-python.json"
    );
    let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    doc["spec"]["plugin_servers"][0]["socket_path"] = json!(socket);
    tweak(&mut doc);
    let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

/// The same with the `enrich` server on the fake's socket.
fn config_for(fake: &Fake, tweak: impl FnOnce(&mut Value)) -> CompiledConfig {
    python_config(fake.socket.to_str().unwrap(), tweak)
}

/// The prepare calls block, so they run off the test's async runtime.
async fn prepare(
    config: CompiledConfig,
    previous: Option<std::sync::Arc<PythonSet>>,
) -> Result<(Option<PythonSet>, Vec<gateway_runtime::PythonReset>), gateway_config::Problem> {
    tokio::task::spawn_blocking(move || PythonSet::prepare(&config, previous.as_deref()))
        .await
        .unwrap()
}

const SCHEMA: &str =
    r#"add-header={"type":"object","required":["value"],"properties":{"value":{"type":"string"}}}"#;

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn prepare_verifies_the_bound_entries_against_the_server() {
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (set, resets) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let set = set.unwrap();
    assert!(resets.is_empty());
    assert!(set.step("add-gateway-header").is_some() && set.step("tier-enrich").is_some());
    assert_eq!(set.status()[0].state, "connected");
    assert_eq!(
        set.owned_headers(0),
        ["x-gateway".to_string(), "x-tier".to_string()]
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_missing_plugin_and_a_refused_config_are_plugin_invalid() {
    // `add-header` (bound by the fail-closed entry 0) is not loaded.
    let fake = Fake::start(&["--plugin", "tier"]);
    let problem = prepare(config_for(&fake, |_| {}), None)
        .await
        .err()
        .unwrap();
    assert_eq!(
        (problem.code, problem.pointer.as_str()),
        ("PLUGIN_INVALID", "/spec/plugins/0/plugin")
    );
    // `tier` (the fail-open entry 1) missing only warns.
    let fake = Fake::start(&["--plugin", SCHEMA]);
    let (set, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    assert!(set.is_some());
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let bad = config_for(&fake, |doc| {
        doc["spec"]["plugins"][0]["config"] = json!({ "value": 7 });
    });
    let problem = prepare(bad, None).await.err().unwrap();
    assert_eq!(
        (problem.code, problem.pointer.as_str()),
        // The pointer names the value the schema refused (spec section 9.6).
        ("PLUGIN_INVALID", "/spec/plugins/0/config/value")
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_unchanged_server_is_carried_over_without_a_new_handshake_and_a_changed_one_is_reset() {
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (first, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    assert!(fake.sees("describe", 2000));
    // Same server definition, one binding's config changed (and accepted by
    // its schema): the client and its connection are reused.
    let changed_config = config_for(&fake, |doc| {
        doc["spec"]["plugins"][0]["config"] = json!({ "value": "other" });
    });
    let (second, resets) = prepare(changed_config, Some(first.clone())).await.unwrap();
    let second = second.unwrap();
    assert!(resets.is_empty());
    assert!(std::sync::Arc::ptr_eq(
        &first.step("tier-enrich").unwrap().client,
        &second.step("tier-enrich").unwrap().client
    ));
    assert_eq!(
        second
            .step("add-gateway-header")
            .unwrap()
            .binding
            .config_json,
        br#"{"value":"other"}"#
    );
    // The connected client answers the check from the `Describe` it already
    // holds, so nothing new goes on the wire. That the handshake is skipped
    // for an unchanged binding is shown by the test with the server down.
    assert!(!fake.sees("describe", 300));
    // A changed server definition gets a new client and is reported.
    let second = std::sync::Arc::new(second);
    let changed_server = config_for(&fake, |doc| {
        doc["spec"]["plugin_servers"][0]["max_in_flight"] = json!(32);
    });
    let (third, resets) = prepare(changed_server, Some(second.clone())).await.unwrap();
    assert_eq!(
        resets,
        [gateway_runtime::PythonReset {
            server: "enrich".into()
        }]
    );
    assert!(!std::sync::Arc::ptr_eq(
        &second.step("tier-enrich").unwrap().client,
        &third.unwrap().step("tier-enrich").unwrap().client
    ));
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_server_that_is_down_at_reload_is_fine_when_it_is_unchanged() {
    let mut fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (first, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    fake.kill();
    assert!(until(5, || !first.status()[0].up).await);
    let (second, resets) = prepare(config_for(&fake, |_| {}), Some(first.clone()))
        .await
        .unwrap();
    assert!(second.is_some() && resets.is_empty());
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_server_no_route_binds_any_more_is_dropped_with_its_client() {
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (first, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    let client = std::sync::Arc::clone(&first.step("tier-enrich").unwrap().client);
    let unbound = config_for(&fake, |doc| {
        doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
    });
    let (second, resets) = prepare(unbound, Some(first.clone())).await.unwrap();
    assert!(second.is_none() && resets.is_empty());
    // Once the old generation lets go, nothing else holds the client.
    drop(first);
    assert_eq!(std::sync::Arc::strong_count(&client), 1);
}

/// A configuration that binds only the fail-open entry, with the server's
/// socket pointing nowhere: it prepares (with a warning) without any server.
fn open_only_config(tweak: impl FnOnce(&mut Value)) -> CompiledConfig {
    python_config("/tmp/zaaf-py-absent/enrich.sock", |doc| {
        doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
        tweak(doc);
    })
}

#[test]
fn a_generation_carries_the_python_set_and_reports_a_changed_server() {
    use gateway_runtime::{Snapshot, prepare_generation};
    let dir = std::path::Path::new(".");
    let first = Snapshot::prepare(open_only_config(|_| {}), 1).unwrap();
    let (set, _) = PythonSet::prepare(first.config(), None).unwrap();
    let first = std::sync::Arc::new(first.with_python(set.map(std::sync::Arc::new)));
    assert!(first.python().is_some());
    // The same definition: one client, no reset.
    let same = prepare_generation(open_only_config(|_| {}), 2, dir, &first).unwrap();
    assert!(same.resets.iter().all(|r| r.kind != "plugin_server"));
    let carried = &same.generation.snapshot;
    assert!(std::sync::Arc::ptr_eq(
        &first.python().unwrap().step("tier-enrich").unwrap().client,
        &carried
            .python()
            .unwrap()
            .step("tier-enrich")
            .unwrap()
            .client
    ));
    // A changed definition: a new client and a `plugin_server` reset.
    let changed = prepare_generation(
        open_only_config(|doc| doc["spec"]["plugin_servers"][0]["max_in_flight"] = json!(32)),
        3,
        dir,
        &first,
    )
    .unwrap();
    let resets: Vec<_> = changed
        .resets
        .iter()
        .filter(|r| r.kind == "plugin_server")
        .map(|r| r.id.as_str())
        .collect();
    assert_eq!(resets, ["enrich"]);
}

/// A set prepared against a fake with both plugins, and the numbers a failed
/// reload must leave alone.
struct Carried {
    fake: Fake,
    first: std::sync::Arc<PythonSet>,
    client: std::sync::Arc<PythonPluginClient>,
    holders: usize,
}

async fn carried() -> Carried {
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (first, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    let client = std::sync::Arc::clone(&first.step("tier-enrich").unwrap().client);
    let holders = std::sync::Arc::strong_count(&client);
    Carried {
        fake,
        first,
        client,
        holders,
    }
}

impl Carried {
    /// A reload that is refused leaves the previous set serving: its server is
    /// still connected and nobody else took hold of its client.
    fn assert_untouched(&self) {
        assert!(self.first.status()[0].up);
        assert_eq!(std::sync::Arc::strong_count(&self.client), self.holders);
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_changed_binding_on_a_carried_server_is_verified_again() {
    let c = carried().await;
    // A config the plugin's schema refuses.
    let bad = config_for(&c.fake, |doc| {
        doc["spec"]["plugins"][0]["config"] = json!({ "value": 7 });
    });
    let problem = prepare(bad, Some(c.first.clone())).await.unwrap_err();
    assert_eq!(
        (problem.code, problem.pointer.as_str()),
        ("PLUGIN_INVALID", "/spec/plugins/0/config/value")
    );
    c.assert_untouched();
    // A newly bound entry for a plugin the server does not list.
    let ghost = config_for(&c.fake, |doc| {
        let mut entry = doc["spec"]["plugins"][0].clone();
        entry["id"] = json!("ghost");
        entry["plugin"] = json!("ghost");
        entry["owned_headers"] = json!(["x-ghost"]);
        doc["spec"]["plugins"].as_array_mut().unwrap().push(entry);
        doc["spec"]["routes"][0]["plugin_ids"] =
            json!(["add-gateway-header", "tier-enrich", "ghost"]);
    });
    let problem = prepare(ghost, Some(c.first.clone())).await.unwrap_err();
    assert_eq!(
        (problem.code, problem.pointer.as_str()),
        ("PLUGIN_INVALID", "/spec/plugins/2/plugin")
    );
    c.assert_untouched();
    // The same entry as a fail-open one only warns.
    let open_ghost = config_for(&c.fake, |doc| {
        let mut entry = doc["spec"]["plugins"][0].clone();
        entry["id"] = json!("ghost");
        entry["plugin"] = json!("ghost");
        entry["owned_headers"] = json!(["x-ghost"]);
        entry["failure_mode"] = json!("open");
        doc["spec"]["plugins"].as_array_mut().unwrap().push(entry);
        doc["spec"]["routes"][0]["plugin_ids"] =
            json!(["add-gateway-header", "tier-enrich", "ghost"]);
    });
    let (set, _) = prepare(open_ghost, Some(c.first.clone())).await.unwrap();
    assert!(set.unwrap().step("ghost").is_some());
    c.assert_untouched();
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_entry_that_only_warned_is_verified_again_when_it_becomes_fail_closed() {
    // `tier` is not listed: the fail-open entry `tier-enrich` only warns.
    let mut fake = Fake::start(&["--plugin", SCHEMA]);
    let (first, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    let to_closed = |fake: &Fake| {
        config_for(fake, |doc| {
            doc["spec"]["plugins"][1]["failure_mode"] = json!("closed");
        })
    };
    let problem = prepare(to_closed(&fake), Some(first.clone()))
        .await
        .unwrap_err();
    assert_eq!(
        (problem.code, problem.pointer.as_str()),
        ("PLUGIN_INVALID", "/spec/plugins/1/plugin")
    );
    // Without a change of mode the same reload still carries over.
    let (same, _) = prepare(config_for(&fake, |_| {}), Some(first.clone()))
        .await
        .unwrap();
    assert!(same.is_some());
    // With the server gone the flip is refused as unreachable.
    fake.kill();
    assert!(until(5, || !first.status()[0].up).await);
    let problem = prepare(to_closed(&fake), Some(first.clone()))
        .await
        .unwrap_err();
    assert_eq!(problem.code, "PLUGIN_UNAVAILABLE");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn only_the_server_no_route_binds_any_more_is_dropped() {
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let other = Fake::start(&["--plugin", "tier"]);
    let two = |fake: &Fake, plugin_ids: Value| {
        config_for(fake, |doc| {
            let mut server = doc["spec"]["plugin_servers"][0].clone();
            server["id"] = json!("other");
            server["socket_path"] = json!(other.socket.to_str().unwrap());
            doc["spec"]["plugin_servers"]
                .as_array_mut()
                .unwrap()
                .push(server);
            let mut entry = doc["spec"]["plugins"][1].clone();
            entry["id"] = json!("other-tier");
            entry["server"] = json!("other");
            entry["owned_headers"] = json!(["x-other"]);
            doc["spec"]["plugins"].as_array_mut().unwrap().push(entry);
            doc["spec"]["routes"][0]["plugin_ids"] = plugin_ids;
        })
    };
    let (first, _) = prepare(
        two(
            &fake,
            json!(["add-gateway-header", "tier-enrich", "other-tier"]),
        ),
        None,
    )
    .await
    .unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    assert_eq!(first.status().len(), 2);
    let kept = std::sync::Arc::clone(&first.step("tier-enrich").unwrap().client);
    let gone = std::sync::Arc::clone(&first.step("other-tier").unwrap().client);
    let (second, resets) = prepare(
        two(&fake, json!(["add-gateway-header", "tier-enrich"])),
        Some(first.clone()),
    )
    .await
    .unwrap();
    let second = second.unwrap();
    assert!(resets.is_empty() && second.status().len() == 1);
    drop(first);
    // The server still bound keeps its client; the other one's last owner is
    // this test.
    assert!(std::sync::Arc::ptr_eq(
        &kept,
        &second.step("tier-enrich").unwrap().client
    ));
    assert_eq!(std::sync::Arc::strong_count(&gone), 1);
}
