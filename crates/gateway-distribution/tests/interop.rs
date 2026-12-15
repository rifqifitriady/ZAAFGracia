//! Proof for C2 spec §4 option B: tonic (no TLS feature) over our OpenSSL
//! connector holds a bidirectional `Connect` stream with a Python grpc.aio
//! server that requires a client certificate. `https` endpoint (so tonic
//! sends `:scheme https`), ALPN `h2`, client certificate seen by the server.
//!
//! Needs a Python with `grpcio` and `cryptography`: `$ZAAF_INTEROP_PYTHON`
//! (rust.yml points it at the end-to-end venv). Ignored by a plain
//! `cargo test`; rust.yml runs it with `--ignored`.
//!
//! `:scheme https` itself is not visible to a grpc.aio handler; the later
//! fake control-plane tests check it.

use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::time::Duration;

use gateway_distribution::connector::{OpenSslConnector, ssl_connector};
use gateway_distribution::proto::configuration_service_client::ConfigurationServiceClient;
use gateway_distribution::proto::{Heartbeat, Hello, NodeMessage, control_message, node_message};
use openssl::pkey::PKey;
use openssl::x509::X509;
use serde_json::Value;
use tonic::transport::Endpoint;

struct Server {
    child: Child,
    stdout: BufReader<ChildStdout>,
    dir: PathBuf,
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Server {
    fn start(name: &str) -> (Server, u16) {
        Server::start_with(name, &[], None)
    }

    /// `args` after the directory. With `trace`, the server's gRPC keepalive trace goes there.
    fn start_with(name: &str, args: &[&str], trace: Option<std::fs::File>) -> (Server, u16) {
        let python = std::env::var("ZAAF_INTEROP_PYTHON").unwrap_or_else(|_| "python3".into());
        let dir = std::env::temp_dir().join(format!("zaaf-interop-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/interop_server.py");
        let mut command = Command::new(&python);
        command
            .arg(script)
            .arg(&dir)
            .args(args)
            .stdout(Stdio::piped());
        if let Some(file) = trace {
            command
                .env("GRPC_VERBOSITY", "debug")
                .env("GRPC_TRACE", "http_keepalive")
                .stderr(file);
        }
        let mut child = command
            .spawn()
            .unwrap_or_else(|e| panic!("cannot run {python}: {e}; set ZAAF_INTEROP_PYTHON"));
        let stdout = BufReader::new(child.stdout.take().unwrap());
        let mut server = Server { child, stdout, dir };
        let line = server.line();
        assert_eq!(line["event"], "listening", "{line}");
        let port = line["port"].as_u64().unwrap() as u16;
        (server, port)
    }

    fn line(&mut self) -> Value {
        let mut text = String::new();
        assert!(
            self.stdout.read_line(&mut text).unwrap() > 0,
            "the interop server exited"
        );
        serde_json::from_str(&text).unwrap()
    }

    fn pem(&self, name: &str) -> Vec<u8> {
        std::fs::read(self.dir.join(name)).unwrap()
    }
}

fn connector(server: &Server, node: &str) -> OpenSslConnector {
    let chain = X509::stack_from_pem(&server.pem(&format!("{node}.crt"))).unwrap();
    let key = PKey::private_key_from_pem(&server.pem(&format!("{node}.key"))).unwrap();
    let trust = X509::stack_from_pem(&server.pem("ca.pem")).unwrap();
    OpenSslConnector::new(ssl_connector(&chain, &key, &trust).unwrap(), "127.0.0.1")
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
}

fn hello() -> NodeMessage {
    NodeMessage {
        payload: Some(node_message::Payload::Hello(Hello {
            node_id: "interop-1".into(),
            ..Hello::default()
        })),
    }
}

fn beat(sequence: u64) -> NodeMessage {
    NodeMessage {
        payload: Some(node_message::Payload::Heartbeat(Heartbeat { sequence })),
    }
}

#[test]
#[ignore = "needs Python with grpcio; rust.yml runs it with --ignored"]
fn a_bidirectional_stream_works_over_mutual_tls() {
    let (mut server, port) = Server::start("ok");
    let connector = connector(&server, "node");
    let replies = runtime().block_on(async move {
        let channel = Endpoint::from_shared(format!("https://127.0.0.1:{port}"))
            .unwrap()
            .connect_with_connector(connector)
            .await
            .expect("mTLS connect");
        let mut client = ConfigurationServiceClient::new(channel)
            .max_decoding_message_size(8 * 1024 * 1024)
            .max_encoding_message_size(256 * 1024);
        let (tx, rx) = tokio::sync::mpsc::channel(4);
        tx.send(hello()).await.unwrap();
        let mut inbound = client
            .connect(tokio_stream::wrappers::ReceiverStream::new(rx))
            .await
            .expect("Connect opened")
            .into_inner();
        let mut sequences = Vec::new();
        for next in 2..=3 {
            let message = tokio::time::timeout(Duration::from_secs(10), inbound.message())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            match message.payload {
                Some(control_message::Payload::Heartbeat(h)) => sequences.push(h.sequence),
                other => panic!("unexpected {other:?}"),
            }
            tx.send(beat(next)).await.unwrap();
        }
        let last = tokio::time::timeout(Duration::from_secs(10), inbound.message())
            .await
            .expect("the last heartbeat arrives within 10 s")
            .unwrap()
            .unwrap();
        if let Some(control_message::Payload::Heartbeat(h)) = last.payload {
            sequences.push(h.sequence);
        }
        drop(tx);
        sequences
    });
    assert_eq!(replies, [1, 2, 3]);
    let peer = server.line();
    assert_eq!(peer["event"], "peer");
    assert_eq!(peer["uris"], serde_json::json!(["zaaf://node/interop-1"]));
    // The first message the server decoded is the Hello: field 1, node id.
    let first = server.line();
    assert_eq!(first["hex"], "0a0b0a09696e7465726f702d31");
}

/// The distributor side: grpc.aio refuses a node certificate from a CA it
/// does not trust. The node side (our connector refusing a server
/// certificate) is covered without Python in `connector.rs`.
#[test]
#[ignore = "needs Python with grpcio; rust.yml runs it with --ignored"]
fn the_server_refuses_a_client_certificate_from_another_ca() {
    let (server, port) = Server::start("stranger");
    let connector = connector(&server, "stranger");
    let result = runtime().block_on(async move {
        let channel = Endpoint::from_shared(format!("https://127.0.0.1:{port}"))
            .unwrap()
            .connect_with_connector(connector)
            .await?;
        let mut client = ConfigurationServiceClient::new(channel);
        let (tx, rx) = tokio::sync::mpsc::channel(1);
        tx.send(hello()).await.unwrap();
        client
            .connect(tokio_stream::wrappers::ReceiverStream::new(rx))
            .await
            .map(|_| ())
            .map_err(|status| Box::new(status) as Box<dyn std::error::Error + Send + Sync>)?;
        Ok::<(), Box<dyn std::error::Error + Send + Sync>>(())
    });
    assert!(
        result.is_err(),
        "the server must refuse the untrusted client"
    );
}

#[test]
#[ignore = "needs Python with grpcio; rust.yml runs it with --ignored"]
fn a_server_name_that_does_not_match_is_refused() {
    let (server, port) = Server::start("name");
    let chain = X509::stack_from_pem(&server.pem("node.crt")).unwrap();
    let key = PKey::private_key_from_pem(&server.pem("node.key")).unwrap();
    let trust = X509::stack_from_pem(&server.pem("ca.pem")).unwrap();
    let wrong = OpenSslConnector::new(
        ssl_connector(&chain, &key, &trust).unwrap(),
        "control.example",
    );
    let error = runtime()
        .block_on(async move {
            Endpoint::from_shared(format!("https://127.0.0.1:{port}"))
                .unwrap()
                .connect_with_connector(wrong)
                .await
        })
        .expect_err("refused");
    // The refusal is the certificate check, not any other failure.
    let mut chain = error.to_string();
    let mut source = std::error::Error::source(&error);
    while let Some(next) = source {
        chain.push_str(&format!(": {next}"));
        source = next.source();
    }
    assert!(
        chain.contains("certificate was refused: hostname mismatch"),
        "{chain}"
    );
}

/// Owner decision OD2: the distributor sends keepalive PINGs (every 20 s, also without data, 10 s
/// to answer). The node's channel is built like `client.rs` builds it (`Endpoint::from_shared`,
/// no keepalive or adaptive-window setting of its own), so it sends no PING that the server could
/// count as abuse, and h2 answers the server's. Here the server pings every 200 ms and cuts a peer
/// that has not answered within 1 s: a stream that stays silent for 3 s and then still gets its
/// answer shows both.
#[test]
#[ignore = "needs Python with grpcio; rust.yml runs it with --ignored"]
fn the_node_answers_the_distributors_keepalive_pings() {
    let trace =
        std::env::temp_dir().join(format!("zaaf-interop-keepalive-{}.log", std::process::id()));
    let (server, port) = Server::start_with(
        "keepalive",
        &["keepalive"],
        Some(std::fs::File::create(&trace).unwrap()),
    );
    let connector = connector(&server, "node");
    let replies = runtime().block_on(async move {
        let channel = Endpoint::from_shared(format!("https://127.0.0.1:{port}"))
            .unwrap()
            .connect_with_connector(connector)
            .await
            .expect("mTLS connect");
        let mut client = ConfigurationServiceClient::new(channel);
        let (tx, rx) = tokio::sync::mpsc::channel(4);
        tx.send(hello()).await.unwrap();
        let mut inbound = client
            .connect(tokio_stream::wrappers::ReceiverStream::new(rx))
            .await
            .expect("Connect opened")
            .into_inner();
        let mut sequences = Vec::new();
        for next in 2..=3 {
            let message = tokio::time::timeout(Duration::from_secs(10), inbound.message())
                .await
                .expect("an answer within 10 s")
                .expect("the stream is still open")
                .expect("a message");
            if let Some(control_message::Payload::Heartbeat(h)) = message.payload {
                sequences.push(h.sequence);
            }
            // No data either way for 3 s: only the server's PINGs and the node's PING ACKs.
            tokio::time::sleep(Duration::from_secs(3)).await;
            tx.send(beat(next)).await.unwrap();
        }
        drop(tx);
        sequences
    });
    drop(server);
    let log = std::fs::read_to_string(&trace).unwrap();
    let _ = std::fs::remove_file(&trace);
    assert_eq!(replies, [1, 2]);
    let pings = log
        .lines()
        .filter(|l| l.contains("Ping") && l.contains("sent"))
        .count();
    assert!(pings >= 10, "the server sent {pings} PINGs:\n{log}");
    assert!(!log.contains("too_many_pings"), "{log}");
}
